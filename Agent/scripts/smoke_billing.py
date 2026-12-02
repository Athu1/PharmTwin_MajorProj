"""End-to-end billing check against a live database.

  py -3 scripts/smoke_billing.py

Creates its own medicines and batches, bills them, cancels the bill and cleans
up after itself. Nothing it touches outlives the run, so it is safe against a
seeded demo database.
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.billing import (  # noqa: E402
    Cart, cancel_bill, checkout, day_summary, get_bill, line_for_medicine,
    render_invoice, search_billable,
)
from services.db import get_connection  # noqa: E402

D = Decimal
PASS, FAIL = [], []
TAG = "SMOKE-BILL"


def check(name: str, got, want) -> None:
    if got == want:
        PASS.append(name)
        print(f"  PASS  {name}")
    else:
        FAIL.append(name)
        print(f"  FAIL  {name}: got {got!r}, want {want!r}")


def _fixture() -> tuple[int, int]:
    """Two medicines with stock, at two GST rates, built just for this run."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            ids = []
            for i, (mrp, rate) in enumerate(((D("100.00"), D("5")), (D("236.00"), D("18")))):
                cur.execute(
                    "INSERT INTO medicines (name, unit_mrp, gst_rate, hsn_code, qty_unit, "
                    "source_system, is_active) VALUES (%s,%s,%s,'3004','UNITS','dev_synthetic',1)",
                    (f"{TAG} Item {i}", mrp, rate),
                )
                mid = int(cur.lastrowid)
                cur.execute(
                    "INSERT INTO medicine_batches (medicine_id, batch_no, expiry_date, "
                    "qty_on_hand, unit_cost, unit_mrp) VALUES (%s,%s,%s,%s,%s,%s)",
                    (mid, f"{TAG}-B{i}", date.today() + timedelta(days=400), 50, mrp / 2, mrp),
                )
                ids.append(mid)
        conn.commit()
        return ids[0], ids[1]
    finally:
        conn.close()


def _on_hand(medicine_id: int) -> float:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(qty_on_hand),0) AS q FROM medicine_batches WHERE medicine_id=%s",
                (medicine_id,),
            )
            return float(cur.fetchone()["q"])
    finally:
        conn.close()


def _cleanup(ids: list[int]) -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT b.bill_id, b.sale_id FROM bills b JOIN bill_items i "
                "ON i.bill_id=b.bill_id WHERE i.medicine_id IN %s", (tuple(ids),)
            )
            rows = cur.fetchall()
            bill_ids = [int(r["bill_id"]) for r in rows]
            sale_ids = [int(r["sale_id"]) for r in rows if r["sale_id"]]
            if bill_ids:
                cur.execute("DELETE FROM bill_items WHERE bill_id IN %s", (tuple(bill_ids),))
                cur.execute("DELETE FROM bills WHERE bill_id IN %s", (tuple(bill_ids),))
            cur.execute("DELETE FROM stock_movements WHERE medicine_id IN %s", (tuple(ids),))
            if sale_ids:
                cur.execute("DELETE FROM sales_items WHERE sale_id IN %s", (tuple(sale_ids),))
                cur.execute("DELETE FROM sales_transactions WHERE sale_id IN %s",
                            (tuple(sale_ids),))
            cur.execute("DELETE FROM sales_items WHERE medicine_id IN %s", (tuple(ids),))
            cur.execute("DELETE FROM recommendations WHERE medicine_id IN %s", (tuple(ids),))
            cur.execute("DELETE FROM medicine_batches WHERE medicine_id IN %s", (tuple(ids),))
            cur.execute("DELETE FROM medicines WHERE medicine_id IN %s", (tuple(ids),))
        conn.commit()
    finally:
        conn.close()


def main() -> int:
    a, b = _fixture()
    try:
        print("\n1. The medicines show up as billable with their stock and tax rate")
        rows = {r["medicine_id"]: r for r in search_billable(TAG, limit=10)}
        check("both found", sorted(rows), sorted([a, b]))
        check("sellable stock counted", float(rows[a]["sellable_qty"]), 50.0)
        check("gst rate carried", float(rows[b]["gst_rate"]), 18.0)

        print("\n2. Build a cart and check the money before anything is written")
        cart = Cart()
        cart.add(line_for_medicine(a, 2))        # 2 x 100.00 @ 5%
        cart.add(line_for_medicine(b, 1))        # 1 x 236.00 @ 18%
        cart.set_bill_discount(amount="36.00")
        t = cart.totals()
        check("gross", t["gross_amount"], D("436.00"))
        check("discount", t["discount_total"], D("36.00"))
        check("subtotal", t["subtotal"], D("400.00"))
        check("taxable + tax == subtotal", t["taxable_amount"] + t["tax_amount"], t["subtotal"])
        check("two tax rate groups", len(t["tax_breakup"]), 2)
        check("stock not touched yet", _on_hand(a), 50.0)

        print("\n3. Finish the bill: one invoice, stock out, in one transaction")
        res = checkout(cart, payment_mode="UPI")
        check("stock went down", _on_hand(a), 48.0)
        check("other line too", _on_hand(b), 49.0)
        bill = get_bill(res["bill_id"])
        check("status FINAL", bill["status"], "FINAL")
        check("invoice number minted", bill["bill_no"].count("/"), 2)
        check("payable stored", D(str(bill["net_payable"])), t["net_payable"])
        check("two lines stored", len(bill["items"]), 2)
        check("batch recorded on the line",
              TAG in str(bill["items"][0]["batch_summary"]), True)
        check("linked to a sale for forecasting", bool(bill["sale_id"]), True)

        print("\n4. Stored tax adds up exactly to what was quoted")
        stored_tax = D(str(bill["cgst_amount"])) + D(str(bill["sgst_amount"])) + D(str(bill["igst_amount"]))
        check("cgst+sgst+igst == tax", stored_tax, D(str(bill["tax_amount"])))
        check("taxable + tax == subtotal",
              D(str(bill["taxable_amount"])) + D(str(bill["tax_amount"])),
              D(str(bill["net_payable"])) - D(str(bill["round_off"])))

        print("\n5. The invoice renders")
        inv = render_invoice(res["bill_id"])
        check("has the invoice number", bill["bill_no"] in inv, True)
        check("has NET PAYABLE", "NET PAYABLE" in inv, True)
        check("says prices include GST", "MRP-inclusive" in inv, True)

        print("\n6. Billing short stock is refused rather than half-written")
        cart2 = Cart()
        cart2.add(line_for_medicine(a, 9999))
        try:
            checkout(cart2)
            check("short stock refused", "no error", "StockError")
        except Exception as exc:  # noqa: BLE001
            check("short stock refused", type(exc).__name__, "StockError")
        check("nothing was deducted", _on_hand(a), 48.0)

        print("\n7. Today's takings include the bill")
        day = day_summary()
        check("at least one bill today", day["n_bills"] >= 1, True)

        print("\n8. Cancelling puts the stock back and keeps the invoice")
        c = cancel_bill(res["bill_id"], "smoke test")
        check("units restored", c["units_restored"], 3.0)
        check("stock back", _on_hand(a), 50.0)
        after = get_bill(res["bill_id"])
        check("status CANCELLED", after["status"], "CANCELLED")
        check("invoice still there", after["bill_no"], bill["bill_no"])
        check("cancelling twice is refused",
              _raises(lambda: cancel_bill(res["bill_id"], "again")), True)

        print(f"\n{'=' * 60}\n{len(PASS)} passed, {len(FAIL)} failed")
        for f in FAIL:
            print(f"  - {f}")
        return 1 if FAIL else 0
    finally:
        _cleanup([a, b])
        print("Fixtures removed.")


def _raises(fn) -> bool:
    try:
        fn()
        return False
    except Exception:  # noqa: BLE001
        return True


if __name__ == "__main__":
    raise SystemExit(main())
