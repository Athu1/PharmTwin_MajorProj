"""Billing arithmetic tests — no database needed.

  py -3 scripts/test_billing_math.py

Everything here is about money being exactly right. The cases that matter are
the ones where naive code quietly loses a paisa: a bill discount split across
three lines, an odd tax amount, mixed GST rates on one invoice.
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.billing import (  # noqa: E402
    BillingError, Cart, CartLine, compute_totals, money,
)

D = Decimal
PASS, FAIL = [], []


def check(name: str, got, want) -> None:
    if got == want:
        PASS.append(name)
        print(f"  PASS  {name}")
    else:
        FAIL.append(name)
        print(f"  FAIL  {name}: got {got!r}, want {want!r}")


def raises(name: str, fn) -> None:
    try:
        fn()
    except BillingError:
        PASS.append(name)
        print(f"  PASS  {name}")
    else:
        FAIL.append(name)
        print(f"  FAIL  {name}: expected BillingError, nothing raised")


def line(mid, name, qty, mrp, rate=5, **kw) -> CartLine:
    return CartLine(medicine_id=mid, name=name, qty=D(str(qty)),
                    unit_mrp=D(str(mrp)), gst_rate=D(str(rate)), **kw)


# ---------------------------------------------------------------- 1. the basic case
print("\n1. MRP is tax-inclusive: tax comes OUT of the price, not on top")
t = compute_totals([line(1, "Crocin 500", 2, "100.00", 5)])
# 2 x 100 = 200 paid.  taxable = 200/1.05 = 190.476..  -> 190.48 ; tax = 9.52
check("line_net is exactly what the customer pays", t["lines"][0]["line_net"], D("200.00"))
check("taxable extracted, not added", t["taxable_amount"], D("190.48"))
check("tax = net - taxable", t["tax_amount"], D("9.52"))
check("cgst half", t["cgst_amount"], D("4.76"))
check("sgst half", t["sgst_amount"], D("4.76"))
check("net payable unchanged by tax", t["net_payable"], D("200.00"))
check("taxable + tax == subtotal", t["taxable_amount"] + t["tax_amount"], t["subtotal"])

print("\n   (the bug this prevents: 200 x 1.05 = 210.00, overcharging the customer ₹10)")

# ---------------------------------------------------------------- 2. odd paisa
print("\n2. An odd tax amount still splits exactly between CGST and SGST")
t = compute_totals([line(1, "Odd", 1, "99.99", 12)])
r = t["lines"][0]
check("cgst + sgst == tax", r["cgst"] + r["sgst"], r["tax"])
check("taxable + tax == line_net", r["taxable_value"] + r["tax"], r["line_net"])

# ---------------------------------------------------------------- 3. line discount
print("\n3. A discount reduces the TAXABLE value (order of operations)")
t = compute_totals([line(1, "Azee 500", 1, "210.00", 5, discount_pct=D("10"))])
r = t["lines"][0]
check("gross before discount", r["line_gross"], D("210.00"))
check("discount 10%", r["discount_amount"], D("21.00"))
check("net after discount", r["line_net"], D("189.00"))
check("taxable from the DISCOUNTED value", r["taxable_value"], D("180.00"))
check("tax from the discounted value", r["tax"], D("9.00"))

# ---------------------------------------------------------------- 4. apportionment
print("\n4. A whole-bill discount splits across lines without losing a paisa")
lines = [line(1, "A", 1, "33.33"), line(2, "B", 1, "33.33"), line(3, "C", 1, "33.34")]
t = compute_totals(lines, bill_discount_amount=D("10.00"))
share_sum = sum(r["discount_amount"] for r in t["lines"])
check("shares add back to the discount", share_sum, D("10.00"))
check("gross - discount == subtotal", t["gross_amount"] - t["discount_total"], t["subtotal"])
check("subtotal is right", t["subtotal"], D("90.00"))

print("\n   same, with a percentage and three uneven lines")
lines = [line(1, "A", 3, "17.00"), line(2, "B", 1, "245.50"), line(3, "C", 7, "9.90")]
t = compute_totals(lines, bill_discount_pct=D("7.5"))
check("shares add back", sum(r["discount_amount"] for r in t["lines"]), t["discount_total"])
check("gross - discount == subtotal", t["gross_amount"] - t["discount_total"], t["subtotal"])

# ---------------------------------------------------------------- 5. mixed rates
print("\n5. Mixed GST rates on one invoice are grouped correctly")
t = compute_totals([
    line(1, "Medicine 5%", 2, "100.00", 5),
    line(2, "Life-saving 0%", 1, "500.00", 0),
    line(3, "Device 18%", 1, "236.00", 18),
])
rates = [b["gst_rate"] for b in t["tax_breakup"]]
check("three rate groups", rates, [D("0"), D("5"), D("18")])
check("0% line pays no tax", t["lines"][1]["tax"], D("0.00"))
check("0% taxable == net", t["lines"][1]["taxable_value"], D("500.00"))
check("18% of 236 inclusive -> 36.00 tax", t["lines"][2]["tax"], D("36.00"))
check("breakup tax == bill tax",
      sum(b["total_tax"] for b in t["tax_breakup"]), t["tax_amount"])

# ---------------------------------------------------------------- 6. inter-state
print("\n6. Inter-state sale uses IGST instead of CGST+SGST")
t = compute_totals([line(1, "X", 1, "105.00", 5)], is_interstate=True)
check("igst carries the whole tax", t["igst_amount"], t["tax_amount"])
check("no cgst", t["cgst_amount"], D("0.00"))
check("no sgst", t["sgst_amount"], D("0.00"))
check("igst value", t["igst_amount"], D("5.00"))

# ---------------------------------------------------------------- 7. exclusive mode
print("\n7. Wholesale mode adds tax on top instead")
t = compute_totals([line(1, "Bulk", 10, "100.00", 5)], price_mode="TAX_EXCLUSIVE")
check("taxable is the quoted price", t["taxable_amount"], D("1000.00"))
check("tax added on top", t["tax_amount"], D("50.00"))
check("payable includes it", t["net_payable"], D("1050.00"))

# ---------------------------------------------------------------- 8. round off
print("\n8. Round-off to the rupee is recorded, not silently dropped")
t = compute_totals([line(1, "Y", 1, "99.49", 5)])
check("subtotal keeps the paise", t["subtotal"], D("99.49"))
check("payable is whole rupees", t["net_payable"], D("99.00"))
check("round off recorded", t["round_off"], D("-0.49"))
check("subtotal + round_off == payable", t["subtotal"] + t["round_off"], t["net_payable"])

t = compute_totals([line(1, "Y", 1, "99.51", 5)])
check("rounds up when it should", t["net_payable"], D("100.00"))
check("round off positive", t["round_off"], D("0.49"))

# ---------------------------------------------------------------- 9. refusals
print("\n9. Impossible bills are refused, not quietly clamped")
raises("discount bigger than the line",
       lambda: compute_totals([line(1, "Z", 1, "50.00", 5, discount_amount=D("60"))]))
raises("bill discount bigger than the bill",
       lambda: compute_totals([line(1, "Z", 1, "50.00", 5)], bill_discount_amount=D("60")))
raises("zero quantity", lambda: line(1, "Z", 0, "50.00"))
raises("negative quantity", lambda: line(1, "Z", -1, "50.00"))
raises("discount over 100%", lambda: line(1, "Z", 1, "50.00", 5, discount_pct=D("120")))

# ---------------------------------------------------------------- 10. the cart
print("\n10. Cart operations: add, merge, change quantity, remove")
cart = Cart()
cart.add(line(1, "A", 2, "100.00"))
cart.add(line(2, "B", 1, "50.00"))
check("two lines", len(cart.lines), 2)
cart.add(line(1, "A", 3, "100.00"))
check("same medicine merges", len(cart.lines), 2)
check("quantity added up", cart.lines[0].qty, D("5.000"))
cart.set_qty(1, 2)
check("quantity set", cart.lines[0].qty, D("2.000"))
check("remove returns True", cart.remove(2), True)
check("one line left", len(cart.lines), 1)
check("removing again returns False", cart.remove(2), False)
cart.set_qty(1, 0)
check("setting qty to 0 removes the line", len(cart.lines), 0)
check("empty cart", cart.is_empty, True)
check("empty cart totals to zero", cart.totals()["net_payable"], D("0.00"))

print("\n11. Unmet demand is carried on the line, not lost")
ln = line(1, "Short", 3, "100.00", requested_qty=D("10"))
check("unmet = asked - given", ln.unmet_qty, D("7.000"))
check("no unmet when fully served", line(1, "Full", 5, "10.00").unmet_qty, D("0"))

print("\n12. money() rounds half-up, like an Indian invoice")
check("0.005 -> 0.01", money("0.005"), D("0.01"))
check("2.675 -> 2.68", money("2.675"), D("2.68"))

print(f"\n{'=' * 60}\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    for f in FAIL:
        print(f"  - {f}")
    raise SystemExit(1)
print("Billing arithmetic is sound.")
