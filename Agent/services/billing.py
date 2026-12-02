"""Counter billing: cart, GST, discounts, invoice (BILL-01).

**The one thing to understand before reading the code.** A retail pharmacy in
India sells at MRP, and the MRP printed on the pack **already includes GST**.
So tax is *extracted* from the line value, never added on top:

    taxable = line_net / (1 + rate)        tax = line_net - taxable

Adding 5% on top of MRP would overcharge the customer and overstate the tax
owed. A discount reduces the taxable value, so it is applied *before* the split.
Intra-state sales split the tax into CGST + SGST (half each); inter-state sales
use IGST instead.

Every amount is a ``Decimal``. Money is never a float: 0.1 + 0.2 != 0.3 in
binary floating point, and an invoice that is one paisa out is a wrong invoice.

Layout of this module:

* ``CartLine`` / ``Cart``      — what the cashier is building. No database.
* ``compute_totals``           — the whole money calculation. Pure, testable.
* ``checkout``                 — the only function that writes. One transaction.
* ``cancel_bill``              — reverses a bill and puts the stock back.
* ``render_invoice``           — the printable invoice.

Stock stays owned by ``stock_movements``/``medicine_batches``. A finalised bill
also writes one ``sales_transactions`` row so demand history and forecasting
keep working unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable

from services.db import get_connection
from services.inventory_write import InventoryGuardError
from services.recommendations import refresh_recommendations_for
from services.stock_ops import StockError, _active_medicine, _fefo_plan, _move, _sales_label, _set_qty

ZERO = Decimal("0.00")
HUNDRED = Decimal("100")

#: GST slabs a user may pick. Most finished medicines sit at 5%; a notified list
#: of life-saving drugs is at 0%; a few non-medicine counter items are higher.
GST_SLABS = (Decimal("0"), Decimal("5"), Decimal("12"), Decimal("18"))
DEFAULT_GST_RATE = Decimal("5")

PAYMENT_MODES = ("CASH", "UPI", "CARD", "CREDIT", "SPLIT")
PRICE_MODES = ("MRP_INCLUSIVE", "TAX_EXCLUSIVE")

#: Channel written on a cancelled bill's sale, so demand aggregation can exclude it.
CANCELLED_CHANNEL = "COUNTER_CANCELLED"


class BillingError(ValueError):
    """Anything the cashier did that cannot be billed (bad qty, discount too big, …)."""


# --------------------------------------------------------------------------- money


def money(value: Any) -> Decimal:
    """Round half-up to paise. Half-up is what Indian invoicing expects."""
    return Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _qty(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def _rupees(value: Decimal) -> Decimal:
    """Round to the nearest whole rupee — the invoice's round-off line."""
    return Decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


# --------------------------------------------------------------------------- cart


@dataclass
class CartLine:
    """One medicine on the bill, as the cashier typed it.

    ``requested_qty`` is what the customer asked for; ``qty`` is what we can
    actually hand over. When they differ the shortfall is recorded as unmet
    demand, which is the signal the forecasting side of the project exists to
    protect — a stockout must not look like a week of low demand.
    """

    medicine_id: int
    name: str
    qty: Decimal
    unit_mrp: Decimal
    gst_rate: Decimal = DEFAULT_GST_RATE
    hsn_code: str | None = None
    qty_unit: str | None = None
    discount_pct: Decimal = ZERO
    discount_amount: Decimal = ZERO       # flat rupees off this line
    requested_qty: Decimal | None = None

    def __post_init__(self) -> None:
        self.qty = _qty(self.qty)
        self.unit_mrp = money(self.unit_mrp)
        self.gst_rate = Decimal(str(self.gst_rate))
        self.discount_pct = Decimal(str(self.discount_pct or 0))
        self.discount_amount = money(self.discount_amount)
        if self.requested_qty is not None:
            self.requested_qty = _qty(self.requested_qty)
        if self.qty <= 0:
            raise BillingError(f"{self.name}: quantity must be more than 0.")
        if self.unit_mrp < 0:
            raise BillingError(f"{self.name}: price cannot be negative.")
        if not (0 <= self.discount_pct <= 100):
            raise BillingError(f"{self.name}: discount % must be between 0 and 100.")
        if self.discount_amount < 0:
            raise BillingError(f"{self.name}: flat discount cannot be negative.")

    @property
    def unmet_qty(self) -> Decimal:
        if self.requested_qty is None:
            return Decimal("0")
        return max(self.requested_qty - self.qty, Decimal("0"))


class Cart:
    """The basket. Holds no connection and writes nothing until ``checkout``."""

    def __init__(
        self,
        *,
        price_mode: str = "MRP_INCLUSIVE",
        is_interstate: bool = False,
        customer_id: int | None = None,
    ) -> None:
        if price_mode not in PRICE_MODES:
            raise BillingError(f"Unknown price mode {price_mode!r}.")
        self.lines: list[CartLine] = []
        self.price_mode = price_mode
        self.is_interstate = bool(is_interstate)
        self.customer_id = customer_id
        self.bill_discount_pct: Decimal = ZERO
        self.bill_discount_amount: Decimal = ZERO
        self.notes: str = ""

    # -- building ----------------------------------------------------------
    def add(self, line: CartLine) -> CartLine:
        """Add a medicine. A medicine already in the cart has its quantity increased."""
        for existing in self.lines:
            if existing.medicine_id == line.medicine_id and existing.unit_mrp == line.unit_mrp:
                existing.qty = _qty(existing.qty + line.qty)
                if line.requested_qty is not None:
                    existing.requested_qty = _qty((existing.requested_qty or existing.qty) + line.requested_qty)
                return existing
        self.lines.append(line)
        return line

    def remove(self, medicine_id: int) -> bool:
        """Drop a medicine from the cart. Returns True if something was removed."""
        before = len(self.lines)
        self.lines = [ln for ln in self.lines if ln.medicine_id != int(medicine_id)]
        return len(self.lines) != before

    def set_qty(self, medicine_id: int, qty: Any) -> None:
        q = _qty(qty)
        if q <= 0:
            self.remove(medicine_id)
            return
        for ln in self.lines:
            if ln.medicine_id == int(medicine_id):
                ln.qty = q
                return
        raise BillingError(f"Medicine {medicine_id} is not in the cart.")

    def set_line_discount(self, medicine_id: int, *, pct: Any = None, amount: Any = None) -> None:
        for ln in self.lines:
            if ln.medicine_id == int(medicine_id):
                if pct is not None:
                    p = Decimal(str(pct))
                    if not (0 <= p <= 100):
                        raise BillingError("Discount % must be between 0 and 100.")
                    ln.discount_pct = p
                if amount is not None:
                    a = money(amount)
                    if a < 0:
                        raise BillingError("Flat discount cannot be negative.")
                    ln.discount_amount = a
                return
        raise BillingError(f"Medicine {medicine_id} is not in the cart.")

    def set_bill_discount(self, *, pct: Any = None, amount: Any = None) -> None:
        """A discount on the whole bill, apportioned across lines at checkout."""
        if pct is not None:
            p = Decimal(str(pct))
            if not (0 <= p <= 100):
                raise BillingError("Bill discount % must be between 0 and 100.")
            self.bill_discount_pct = p
        if amount is not None:
            a = money(amount)
            if a < 0:
                raise BillingError("Bill discount cannot be negative.")
            self.bill_discount_amount = a

    def clear(self) -> None:
        self.lines = []
        self.bill_discount_pct = ZERO
        self.bill_discount_amount = ZERO
        self.notes = ""

    @property
    def is_empty(self) -> bool:
        return not self.lines

    def totals(self) -> dict[str, Any]:
        return compute_totals(
            self.lines,
            bill_discount_pct=self.bill_discount_pct,
            bill_discount_amount=self.bill_discount_amount,
            is_interstate=self.is_interstate,
            price_mode=self.price_mode,
        )


# --------------------------------------------------------------------------- maths


def _apportion(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Split ``total`` across ``weights`` so the parts add back to exactly ``total``.

    Largest-remainder method: round each share down to paise, then hand the
    leftover paise out one at a time to the lines with the biggest remainder.
    Without this, a ₹100 discount over three lines loses or gains a paisa and
    the invoice stops adding up.
    """
    n = len(weights)
    if n == 0 or total <= 0:
        return [ZERO] * n
    base = sum(weights)
    if base <= 0:
        return [ZERO] * n

    exact = [(total * w) / base for w in weights]
    floors = [e.quantize(Decimal("0.01"), rounding="ROUND_DOWN") for e in exact]
    shortfall = total - sum(floors)
    paise = int((shortfall * 100).to_integral_value(rounding=ROUND_HALF_UP))
    order = sorted(range(n), key=lambda i: exact[i] - floors[i], reverse=True)
    for k in range(max(paise, 0)):
        floors[order[k % n]] += Decimal("0.01")
    return floors


def compute_totals(
    lines: Iterable[CartLine],
    *,
    bill_discount_pct: Any = 0,
    bill_discount_amount: Any = 0,
    is_interstate: bool = False,
    price_mode: str = "MRP_INCLUSIVE",
) -> dict[str, Any]:
    """The whole money calculation. No database, no side effects.

    Returns the per-line breakdown and the bill totals. Guarantees, each
    asserted at the end and covered by ``scripts/test_billing_math.py``:

    * ``taxable + tax == line_net`` exactly, on every line
    * ``cgst + sgst + igst == tax`` on every line
    * ``gross - discount_total == sum(line_net)``  (MRP-inclusive mode)
    * ``net_payable == sum(line_net) + round_off``
    """
    lines = list(lines)
    if price_mode not in PRICE_MODES:
        raise BillingError(f"Unknown price mode {price_mode!r}.")
    if not lines:
        return {
            "lines": [], "gross_amount": ZERO, "line_discount_total": ZERO,
            "bill_discount_amount": ZERO, "discount_total": ZERO, "taxable_amount": ZERO,
            "cgst_amount": ZERO, "sgst_amount": ZERO, "igst_amount": ZERO, "tax_amount": ZERO,
            "subtotal": ZERO, "round_off": ZERO, "net_payable": ZERO,
            "tax_breakup": [], "is_interstate": bool(is_interstate), "price_mode": price_mode,
        }

    # 1. line gross and the line's own discount
    gross: list[Decimal] = []
    line_disc: list[Decimal] = []
    for ln in lines:
        g = money(ln.qty * ln.unit_mrp)
        d = money(g * ln.discount_pct / HUNDRED) + ln.discount_amount
        if d > g:
            raise BillingError(
                f"{ln.name}: discount ₹{d} is more than the line value ₹{g}."
            )
        gross.append(g)
        line_disc.append(money(d))

    after_line = [g - d for g, d in zip(gross, line_disc)]

    # 2. whole-bill discount, apportioned in proportion to what each line is worth
    base = sum(after_line)
    bill_pct = Decimal(str(bill_discount_pct or 0))
    bill_flat = money(bill_discount_amount)
    bill_disc = money(base * bill_pct / HUNDRED) + bill_flat
    if bill_disc > base:
        raise BillingError(
            f"Bill discount ₹{bill_disc} is more than the bill value ₹{base}."
        )
    shares = _apportion(bill_disc, after_line)

    # 3. per line: net, then split tax out of it (or add it on, in exclusive mode)
    out_lines: list[dict[str, Any]] = []
    for i, ln in enumerate(lines):
        rate = Decimal(str(ln.gst_rate))
        after_bill = after_line[i] - shares[i]

        if price_mode == "MRP_INCLUSIVE":
            # MRP already contains the tax: take it back out.
            taxable = money(after_bill / (Decimal("1") + rate / HUNDRED))
            tax = after_bill - taxable          # exact by construction
            line_net = after_bill
        else:
            # Wholesale / B2B: the price quoted is before tax.
            taxable = after_bill
            tax = money(taxable * rate / HUNDRED)
            line_net = taxable + tax

        if is_interstate:
            cgst = sgst = ZERO
            igst = tax
        else:
            cgst = money(tax / 2)
            sgst = tax - cgst                   # exact: the odd paisa goes to SGST
            igst = ZERO

        out_lines.append({
            "line_no": i + 1,
            "medicine_id": ln.medicine_id,
            "description": ln.name,
            "hsn_code": ln.hsn_code,
            "gst_rate": rate,
            "qty": ln.qty,
            "qty_unit": ln.qty_unit,
            "unit_mrp": ln.unit_mrp,
            "line_gross": gross[i],
            "discount_pct": ln.discount_pct,
            "discount_amount": money(line_disc[i] + shares[i]),
            "line_net": line_net,
            "taxable_value": taxable,
            "cgst": cgst,
            "sgst": sgst,
            "igst": igst,
            "tax": tax,
            "unmet_qty": ln.unmet_qty,
        })

    subtotal = sum(r["line_net"] for r in out_lines)
    net_payable = _rupees(subtotal)
    round_off = money(net_payable - subtotal)

    totals = {
        "lines": out_lines,
        "gross_amount": money(sum(gross)),
        "line_discount_total": money(sum(line_disc)),
        "bill_discount_amount": bill_disc,
        "discount_total": money(sum(line_disc) + bill_disc),
        "taxable_amount": money(sum(r["taxable_value"] for r in out_lines)),
        "cgst_amount": money(sum(r["cgst"] for r in out_lines)),
        "sgst_amount": money(sum(r["sgst"] for r in out_lines)),
        "igst_amount": money(sum(r["igst"] for r in out_lines)),
        "tax_amount": money(sum(r["tax"] for r in out_lines)),
        "subtotal": money(subtotal),
        "round_off": round_off,
        "net_payable": money(net_payable),
        "tax_breakup": _tax_breakup(out_lines, is_interstate),
        "is_interstate": bool(is_interstate),
        "price_mode": price_mode,
    }

    # Invariants. If one of these ever fails the invoice is wrong, and a wrong
    # invoice is worse than no invoice — so fail loudly rather than print it.
    for r in out_lines:
        assert r["taxable_value"] + r["tax"] == r["line_net"], r
        assert r["cgst"] + r["sgst"] + r["igst"] == r["tax"], r
    if price_mode == "MRP_INCLUSIVE":
        assert totals["gross_amount"] - totals["discount_total"] == totals["subtotal"], totals
    assert totals["taxable_amount"] + totals["tax_amount"] == totals["subtotal"], totals
    assert totals["subtotal"] + totals["round_off"] == totals["net_payable"], totals
    return totals


def _tax_breakup(out_lines: list[dict[str, Any]], is_interstate: bool) -> list[dict[str, Any]]:
    """Tax grouped by rate — the summary block a GST invoice must carry."""
    by_rate: dict[Decimal, dict[str, Decimal]] = {}
    for r in out_lines:
        slot = by_rate.setdefault(
            r["gst_rate"], {"taxable": ZERO, "cgst": ZERO, "sgst": ZERO, "igst": ZERO}
        )
        slot["taxable"] += r["taxable_value"]
        slot["cgst"] += r["cgst"]
        slot["sgst"] += r["sgst"]
        slot["igst"] += r["igst"]
    return [
        {
            "gst_rate": rate,
            "taxable": money(v["taxable"]),
            "cgst": money(v["cgst"]),
            "sgst": money(v["sgst"]),
            "igst": money(v["igst"]),
            "total_tax": money(v["cgst"] + v["sgst"] + v["igst"]),
            "half_rate": (rate / 2).normalize(),
            "is_interstate": is_interstate,
        }
        for rate, v in sorted(by_rate.items())
    ]


# --------------------------------------------------------------------------- lookups


def _meta(cur, key: str, default: str = "") -> str:
    cur.execute("SELECT meta_value FROM app_meta WHERE meta_key=%s", (key,))
    row = cur.fetchone()
    return str(row["meta_value"]) if row and row["meta_value"] is not None else default


def search_billable(search: str = "", limit: int = 40) -> list[dict[str, Any]]:
    """Medicines the cashier can scan or type, with sellable (non-expired) stock."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            params: list[Any] = []
            where = (
                "m.source_system IN ('dev_synthetic','pharmacy','sponsor') AND m.is_active = 1"
            )
            if search.strip():
                where += " AND (m.name LIKE %s OR m.sku_code LIKE %s)"
                q = f"%{search.strip()}%"
                params.extend([q, q])
            params.append(int(limit))
            cur.execute(
                f"""
                SELECT m.medicine_id, m.sku_code, m.name, m.unit_mrp, m.qty_unit,
                       COALESCE(m.gst_rate, 5.00) AS gst_rate, m.hsn_code,
                       COALESCE(SUM(CASE WHEN b.expiry_date >= CURDATE()
                                         THEN b.qty_on_hand ELSE 0 END), 0) AS sellable_qty,
                       MIN(CASE WHEN b.expiry_date >= CURDATE() AND b.qty_on_hand > 0
                                THEN b.expiry_date END) AS nearest_expiry,
                       MIN(CASE WHEN b.expiry_date >= CURDATE() AND b.qty_on_hand > 0
                                THEN b.unit_mrp END) AS batch_mrp
                FROM medicines m
                LEFT JOIN medicine_batches b ON b.medicine_id = m.medicine_id
                WHERE {where}
                GROUP BY m.medicine_id
                ORDER BY m.name
                LIMIT %s
                """,
                params,
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    for r in rows:
        # The price printed on the pack wins over the catalogue price.
        r["effective_mrp"] = r["batch_mrp"] if r.get("batch_mrp") is not None else r["unit_mrp"]
    return list(rows)


def line_for_medicine(medicine_id: int, qty: Any, *, requested_qty: Any = None) -> CartLine:
    """Build a cart line from the database: current MRP, GST rate and unit."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT m.medicine_id, m.name, m.unit_mrp, m.qty_unit, m.hsn_code,
                       COALESCE(m.gst_rate, 5.00) AS gst_rate,
                       (SELECT b.unit_mrp FROM medicine_batches b
                         WHERE b.medicine_id = m.medicine_id AND b.qty_on_hand > 0
                           AND b.expiry_date >= CURDATE() AND b.unit_mrp IS NOT NULL
                         ORDER BY b.expiry_date ASC LIMIT 1) AS batch_mrp
                FROM medicines m WHERE m.medicine_id=%s AND m.is_active=1
                """,
                (int(medicine_id),),
            )
            m = cur.fetchone()
            if not m:
                raise BillingError(f"Medicine {medicine_id} is not available for billing.")
    finally:
        conn.close()
    mrp = m["batch_mrp"] if m["batch_mrp"] is not None else m["unit_mrp"]
    if mrp is None:
        raise BillingError(f"{m['name']} has no MRP set — add a price before billing it.")
    return CartLine(
        medicine_id=int(m["medicine_id"]),
        name=str(m["name"]),
        qty=qty,
        unit_mrp=mrp,
        gst_rate=Decimal(str(m["gst_rate"])),
        hsn_code=m.get("hsn_code"),
        qty_unit=m.get("qty_unit"),
        requested_qty=requested_qty,
    )


# --------------------------------------------------------------------------- customers


def upsert_customer(
    name: str, *, phone: str | None = None, gstin: str | None = None,
    state_code: str | None = None, address_line: str | None = None,
) -> int:
    """Create or update a customer by phone. Returns the customer_id."""
    name = (name or "").strip()
    if not name:
        raise BillingError("Customer name cannot be empty.")
    phone = (phone or "").strip() or None
    gstin = (gstin or "").strip().upper() or None
    if gstin and len(gstin) != 15:
        raise BillingError("A GSTIN is exactly 15 characters.")
    if gstin and not state_code:
        state_code = gstin[:2]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if phone:
                cur.execute("SELECT customer_id FROM customers WHERE phone=%s", (phone,))
                row = cur.fetchone()
                if row:
                    cur.execute(
                        "UPDATE customers SET name=%s, gstin=%s, state_code=%s, "
                        "address_line=%s, is_active=1 WHERE customer_id=%s",
                        (name, gstin, state_code, address_line, row["customer_id"]),
                    )
                    conn.commit()
                    return int(row["customer_id"])
            cur.execute(
                "INSERT INTO customers (name, phone, gstin, state_code, address_line) "
                "VALUES (%s,%s,%s,%s,%s)",
                (name, phone, gstin, state_code, address_line),
            )
            cid = int(cur.lastrowid)
        conn.commit()
        return cid
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def search_customers(search: str = "", limit: int = 25) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            params: list[Any] = []
            where = "is_active = 1"
            if search.strip():
                where += " AND (name LIKE %s OR phone LIKE %s)"
                q = f"%{search.strip()}%"
                params.extend([q, q])
            params.append(int(limit))
            cur.execute(
                f"SELECT customer_id, name, phone, gstin, state_code FROM customers "
                f"WHERE {where} ORDER BY name LIMIT %s",
                params,
            )
            return list(cur.fetchall())
    finally:
        conn.close()


# --------------------------------------------------------------------------- bill number


def _fy_label(when: date) -> str:
    """Indian financial year: April to March. 2026-12-02 -> '2026-27'."""
    y = when.year if when.month >= 4 else when.year - 1
    return f"{y}-{str(y + 1)[-2:]}"


def _next_bill_no(cur, when: datetime, prefix: str) -> str:
    """Mint the next invoice number, with the counter row locked.

    Locking makes the sequence gap-free and collision-free even if two counters
    check out at the same moment.
    """
    fy = _fy_label(when.date())
    cur.execute("SELECT last_no FROM bill_counters WHERE fy_label=%s FOR UPDATE", (fy,))
    row = cur.fetchone()
    if row is None:
        cur.execute("INSERT INTO bill_counters (fy_label, last_no) VALUES (%s, 0)", (fy,))
        cur.execute("SELECT last_no FROM bill_counters WHERE fy_label=%s FOR UPDATE", (fy,))
        row = cur.fetchone()
    nxt = int(row["last_no"]) + 1
    cur.execute("UPDATE bill_counters SET last_no=%s WHERE fy_label=%s", (nxt, fy))
    return f"{prefix}/{fy}/{nxt:05d}"


# --------------------------------------------------------------------------- checkout


def checkout(
    cart: Cart,
    *,
    payment_mode: str = "CASH",
    amount_paid: Any = None,
    billed_at: datetime | None = None,
    allow_partial: bool = False,
) -> dict[str, Any]:
    """Finalise the cart: one invoice, one stock deduction, one database transaction.

    Nothing is written unless everything succeeds. If any line cannot be served
    from sellable (non-expired) stock the whole checkout is refused and the
    error names the medicine and what is actually available, so the cashier can
    reduce the quantity rather than discover a half-written bill.
    """
    if cart.is_empty:
        raise BillingError("The cart is empty.")
    if payment_mode not in PAYMENT_MODES:
        raise BillingError(f"Unknown payment mode {payment_mode!r}.")

    when = billed_at or datetime.now()
    totals = cart.totals()                      # validates discounts before touching the DB

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            prefix = _meta(cur, "invoice_prefix", "BM") or "BM"

            # 1. Plan every line first. Refuse the whole bill if any line is short.
            plans: dict[int, dict[str, Any]] = {}
            for ln in cart.lines:
                _active_medicine(cur, ln.medicine_id)
                plan = _fefo_plan(cur, ln.medicine_id, float(ln.qty), lock=True)
                if plan["short"] > 0 and not allow_partial:
                    raise StockError(
                        f"{ln.name}: only {plan['fulfilled']:.0f} sellable units in stock "
                        f"(billed {ln.qty}). Nothing was saved."
                    )
                plans[ln.medicine_id] = plan

            # 2. The sale: stock out, ledger rows, unmet demand.
            cur.execute(
                "INSERT INTO sales_transactions (sold_at, channel, source_system) "
                "VALUES (%s,'COUNTER',%s)",
                (when, _sales_label(cur)),
            )
            sale_id = int(cur.lastrowid)

            batch_summary: dict[int, str] = {}
            for ln in cart.lines:
                plan = plans[ln.medicine_id]
                price = float(ln.unit_mrp)
                parts: list[str] = []
                for a in plan["allocations"]:
                    _set_qty(cur, a["batch_id"], -a["take"])
                    cur.execute(
                        "INSERT INTO sales_items "
                        "(sale_id, medicine_id, batch_id, qty, unmet_qty, unit_price) "
                        "VALUES (%s,%s,%s,%s,0,%s)",
                        (sale_id, ln.medicine_id, a["batch_id"], a["take"], price),
                    )
                    _move(cur, ln.medicine_id, a["batch_id"], "SALE", -a["take"], price,
                          "bills", None, when)
                    parts.append(f"{a['batch_no']} exp {a['expiry_date']} x{a['take']:g}")
                batch_summary[ln.medicine_id] = ", ".join(parts)[:255]

                # Demand we could not serve: the customer asked, we had none.
                # This is what keeps a stockout from looking like a quiet week.
                unmet = float(ln.unmet_qty) + float(plan["short"])
                if unmet > 0:
                    cur.execute(
                        "INSERT INTO sales_items "
                        "(sale_id, medicine_id, batch_id, qty, unmet_qty, unit_price) "
                        "VALUES (%s,%s,NULL,0,%s,%s)",
                        (sale_id, ln.medicine_id, unmet, price),
                    )

            # 3. The bill.
            bill_no = _next_bill_no(cur, when, prefix)
            paid = money(amount_paid) if amount_paid is not None else totals["net_payable"]
            cur.execute(
                """
                INSERT INTO bills
                  (bill_no, customer_id, sale_id, billed_at, status, price_mode, is_interstate,
                   gross_amount, line_discount_total, bill_discount_amount, discount_total,
                   taxable_amount, cgst_amount, sgst_amount, igst_amount, tax_amount,
                   round_off, net_payable, payment_mode, amount_paid, notes, source_system)
                VALUES (%s,%s,%s,%s,'FINAL',%s,%s,
                        %s,%s,%s,%s,
                        %s,%s,%s,%s,%s,
                        %s,%s,%s,%s,%s,%s)
                """,
                (
                    bill_no, cart.customer_id, sale_id, when, cart.price_mode,
                    1 if cart.is_interstate else 0,
                    totals["gross_amount"], totals["line_discount_total"],
                    totals["bill_discount_amount"], totals["discount_total"],
                    totals["taxable_amount"], totals["cgst_amount"], totals["sgst_amount"],
                    totals["igst_amount"], totals["tax_amount"],
                    totals["round_off"], totals["net_payable"], payment_mode, paid,
                    cart.notes[:255] or None, _sales_label(cur),
                ),
            )
            bill_id = int(cur.lastrowid)

            for r in totals["lines"]:
                cur.execute(
                    """
                    INSERT INTO bill_items
                      (bill_id, line_no, medicine_id, description, hsn_code, gst_rate,
                       qty, qty_unit, unit_mrp, line_gross, discount_pct, discount_amount,
                       line_net, taxable_value, cgst, sgst, igst, batch_summary)
                    VALUES (%s,%s,%s,%s,%s,%s, %s,%s,%s,%s,%s,%s, %s,%s,%s,%s,%s,%s)
                    """,
                    (
                        bill_id, r["line_no"], r["medicine_id"], r["description"],
                        r["hsn_code"], r["gst_rate"], r["qty"], r["qty_unit"], r["unit_mrp"],
                        r["line_gross"], r["discount_pct"], r["discount_amount"],
                        r["line_net"], r["taxable_value"], r["cgst"], r["sgst"], r["igst"],
                        batch_summary.get(r["medicine_id"]),
                    ),
                )

            # Point the stock ledger at the bill now that it has an id.
            cur.execute(
                "UPDATE stock_movements SET ref_id=%s "
                "WHERE ref_table='bills' AND ref_id IS NULL AND occurred_at=%s",
                (bill_id, when),
            )
            refresh_recommendations_for(cur, [ln.medicine_id for ln in cart.lines])

        conn.commit()
        return {"bill_id": bill_id, "bill_no": bill_no, "sale_id": sale_id, **totals}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def cancel_bill(bill_id: int, reason: str = "") -> dict[str, Any]:
    """Void a bill and put the stock back on the shelf, in one transaction.

    The sale rows are never deleted — a ledger you can delete from is not a
    ledger. Instead the stock is returned with RETURN_IN movements and the
    sale's channel is marked ``COUNTER_CANCELLED`` so demand aggregation can
    exclude it.
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT bill_id, bill_no, sale_id, status, billed_at, net_payable "
                "FROM bills WHERE bill_id=%s FOR UPDATE",
                (int(bill_id),),
            )
            bill = cur.fetchone()
            if not bill:
                raise BillingError(f"Bill {bill_id} not found.")
            if bill["status"] == "CANCELLED":
                raise BillingError(f"Bill {bill['bill_no']} is already cancelled.")

            when = datetime.now()
            restored = 0.0
            if bill["sale_id"]:
                cur.execute(
                    "SELECT medicine_id, batch_id, qty FROM sales_items "
                    "WHERE sale_id=%s AND batch_id IS NOT NULL AND qty > 0",
                    (int(bill["sale_id"]),),
                )
                for row in cur.fetchall():
                    _set_qty(cur, int(row["batch_id"]), float(row["qty"]))
                    _move(cur, int(row["medicine_id"]), int(row["batch_id"]), "RETURN_IN",
                          float(row["qty"]), None, "bills", int(bill_id), when)
                    restored += float(row["qty"])
                cur.execute(
                    "UPDATE sales_transactions SET channel=%s WHERE sale_id=%s",
                    (CANCELLED_CHANNEL, int(bill["sale_id"])),
                )
                cur.execute(
                    "SELECT DISTINCT medicine_id FROM sales_items WHERE sale_id=%s",
                    (int(bill["sale_id"]),),
                )
                refresh_recommendations_for(cur, [int(r["medicine_id"]) for r in cur.fetchall()])

            cur.execute(
                "UPDATE bills SET status='CANCELLED', cancelled_at=%s, cancel_reason=%s "
                "WHERE bill_id=%s",
                (when, (reason or "")[:255] or None, int(bill_id)),
            )
        conn.commit()
        return {
            "bill_id": int(bill_id), "bill_no": bill["bill_no"],
            "units_restored": restored, "cancelled_at": when,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# --------------------------------------------------------------------------- read back


def get_bill(bill_id: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT b.*, c.name AS customer_name, c.phone AS customer_phone,
                       c.gstin AS customer_gstin, c.address_line AS customer_address
                FROM bills b LEFT JOIN customers c ON c.customer_id = b.customer_id
                WHERE b.bill_id=%s
                """,
                (int(bill_id),),
            )
            bill = cur.fetchone()
            if not bill:
                raise BillingError(f"Bill {bill_id} not found.")
            cur.execute(
                "SELECT * FROM bill_items WHERE bill_id=%s ORDER BY line_no", (int(bill_id),)
            )
            bill["items"] = list(cur.fetchall())
            bill["shop"] = {
                k: _meta(cur, k) for k in
                ("shop_name", "shop_address", "shop_gstin", "shop_state_code")
            }
        return bill
    finally:
        conn.close()


def list_bills(limit: int = 50, *, include_cancelled: bool = True) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            where = "" if include_cancelled else "WHERE b.status='FINAL'"
            cur.execute(
                f"""
                SELECT b.bill_id, b.bill_no, b.billed_at, b.status, b.net_payable,
                       b.tax_amount, b.discount_total, b.payment_mode,
                       COALESCE(c.name,'Walk-in') AS customer_name,
                       (SELECT COUNT(*) FROM bill_items i WHERE i.bill_id=b.bill_id) AS n_items
                FROM bills b LEFT JOIN customers c ON c.customer_id=b.customer_id
                {where}
                ORDER BY b.billed_at DESC, b.bill_id DESC
                LIMIT %s
                """,
                (int(limit),),
            )
            return list(cur.fetchall())
    finally:
        conn.close()


def day_summary(on: date | None = None) -> dict[str, Any]:
    """Counter takings for a day — what the shop reconciles the cash drawer against."""
    day = on or date.today()
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS n_bills,
                       COALESCE(SUM(net_payable),0) AS net_payable,
                       COALESCE(SUM(tax_amount),0)  AS tax_amount,
                       COALESCE(SUM(discount_total),0) AS discount_total
                FROM bills WHERE DATE(billed_at)=%s AND status='FINAL'
                """,
                (day,),
            )
            row = cur.fetchone() or {}
            cur.execute(
                "SELECT payment_mode, COUNT(*) AS n, COALESCE(SUM(net_payable),0) AS amount "
                "FROM bills WHERE DATE(billed_at)=%s AND status='FINAL' GROUP BY payment_mode",
                (day,),
            )
            row["by_payment_mode"] = list(cur.fetchall())
            cur.execute(
                "SELECT COUNT(*) AS n FROM bills WHERE DATE(billed_at)=%s AND status='CANCELLED'",
                (day,),
            )
            row["n_cancelled"] = int((cur.fetchone() or {"n": 0})["n"])
            row["day"] = str(day)
            return row
    finally:
        conn.close()


# --------------------------------------------------------------------------- invoice


def render_invoice(bill_id: int, width: int = 78) -> str:
    """A plain-text GST invoice, sized for a counter printer."""
    b = get_bill(bill_id)
    shop = b["shop"]
    out: list[str] = []
    line = "-" * width

    def centre(s: str) -> str:
        return s.center(width)

    out.append(centre(shop.get("shop_name") or "PHARMACY"))
    if shop.get("shop_address"):
        out.append(centre(shop["shop_address"]))
    if shop.get("shop_gstin"):
        out.append(centre(f"GSTIN: {shop['shop_gstin']}"))
    out.append(centre("TAX INVOICE" if not b["is_interstate"] else "TAX INVOICE (INTER-STATE)"))
    if b["status"] == "CANCELLED":
        out.append(centre("*** CANCELLED ***"))
    out.append(line)
    out.append(f"Invoice : {b['bill_no']}")
    out.append(f"Date    : {b['billed_at']:%d-%m-%Y %H:%M}")
    out.append(f"Customer: {b.get('customer_name') or 'Walk-in'}"
               + (f"  ({b['customer_phone']})" if b.get("customer_phone") else ""))
    if b.get("customer_gstin"):
        out.append(f"Buyer GSTIN: {b['customer_gstin']}")
    out.append(line)
    out.append(f"{'#':<3}{'Item':<30}{'HSN':<7}{'Qty':>5}{'MRP':>9}{'Disc':>8}{'Amount':>10}")
    out.append(line)
    for it in b["items"]:
        name = str(it["description"])[:29]
        out.append(
            f"{it['line_no']:<3}{name:<30}{str(it['hsn_code'] or ''):<7}"
            f"{float(it['qty']):>5g}{float(it['unit_mrp']):>9.2f}"
            f"{float(it['discount_amount']):>8.2f}{float(it['line_net']):>10.2f}"
        )
        if it.get("batch_summary"):
            out.append(f"   {str(it['batch_summary'])[:width - 4]}")
    out.append(line)

    def row(label: str, value: Any, dash: bool = False) -> str:
        v = f"{'-' if dash else ''}{float(value):.2f}"
        return f"{label:>{width - 12}}{v:>12}"

    out.append(row("Gross", b["gross_amount"]))
    if float(b["discount_total"]):
        out.append(row("Discount", b["discount_total"], dash=True))
    out.append(row("Taxable value", b["taxable_amount"]))
    if b["is_interstate"]:
        out.append(row("IGST", b["igst_amount"]))
    else:
        out.append(row("CGST", b["cgst_amount"]))
        out.append(row("SGST", b["sgst_amount"]))
    if float(b["round_off"]):
        out.append(row("Round off", b["round_off"]))
    out.append(line)
    out.append(f"{'NET PAYABLE':>{width - 12}}{float(b['net_payable']):>12.2f}")
    out.append(line)
    out.append(f"Payment: {b['payment_mode']}    Paid: {float(b['amount_paid']):.2f}")
    out.append("")
    out.append(centre("Prices are MRP-inclusive of GST."
                      if b["price_mode"] == "MRP_INCLUSIVE" else "Prices are exclusive of GST."))
    out.append(centre("Medicines are not returnable once sold. Keep this invoice."))
    return "\n".join(out)
