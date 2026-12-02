# Counter Billing — PharmTwinAI

Cart, GST, discounts and the printed invoice. Code in `services/billing.py`,
schema in `db/migrations/004_billing.sql`, desktop page **Counter billing**.

---

## 1. The one thing to get right

> **MRP already includes GST.** Tax is taken *out* of the price, never added on
> top.

A pharmacy in India sells at the Maximum Retail Price printed on the pack, and
that price is inclusive of all taxes. So:

```
taxable value = line_net / (1 + rate)
tax           = line_net − taxable value
```

For 2 × ₹100 at 5%: the customer pays **₹200**, of which ₹190.48 is the taxable
value and ₹9.52 is GST (₹4.76 CGST + ₹4.76 SGST).

The common mistake is `200 × 1.05 = 210`, which overcharges the customer by ₹10
and overstates the tax owed. Acceptance check **H01** exists to stop that
regressing.

---

## 2. Order of operations

The sequence matters, because a discount changes the tax.

```
1. line_gross   = qty × MRP
2. line_disc    = line_gross × disc% + flat discount        (per line)
3. after_line   = line_gross − line_disc
4. bill_disc    = Σafter_line × bill% + flat                (whole bill)
5.               apportioned across lines ∝ after_line
6. line_net     = after_line − that line's share
7. taxable      = line_net / (1 + rate)         ← tax comes out of the discounted value
8. tax          = line_net − taxable
9. cgst = sgst  = tax / 2        (intra-state)
   igst         = tax            (inter-state)
10. net_payable = round(Σ line_net)    round_off = net_payable − Σ line_net
```

**Why the whole-bill discount is apportioned.** Lines can sit at different GST
rates. A ₹100 discount on a bill holding a 5% item and an 18% item reduces the
tax by different amounts on each, so the discount has to be split across the
lines before the tax is worked out — not subtracted from the total afterwards.

**Why apportionment uses largest-remainder.** Splitting ₹10 across three equal
lines gives ₹3.333… each. Rounding each to ₹3.33 loses a paisa, and then the
invoice does not add up. The code rounds each share down, then hands the
leftover paise to the lines with the biggest remainder, so the shares always
sum to exactly the discount. Checks **H02** and the unit tests pin this.

---

## 3. Why `Decimal`, never `float`

`0.1 + 0.2 == 0.30000000000000004` in binary floating point. On one line that
is invisible; across a day's invoices it becomes a reconciliation that does not
balance. Every amount in this module is a `decimal.Decimal`, rounded half-up to
paise — half-up being the convention Indian invoicing uses.

Four invariants are asserted on every calculation, so a wrong invoice fails
loudly instead of printing:

| Invariant | Meaning |
|---|---|
| `taxable + tax == line_net` | the tax split loses nothing |
| `cgst + sgst + igst == tax` | the odd paisa goes to SGST, never vanishes |
| `gross − discount_total == subtotal` | discounts add up (MRP-inclusive mode) |
| `subtotal + round_off == net_payable` | rounding is recorded, not absorbed |

---

## 4. GST rates

Rates live **per medicine** (`medicines.gst_rate`), defaulting to 5%, with the
tariff heading in `medicines.hsn_code` (3004 for packaged medicaments).

Since the September 2025 rationalisation most finished medicines are at **5%**,
a notified list of life-saving drugs is at **0%**, and some non-medicine counter
items are higher. The rate is a per-medicine column precisely because this
changes: a rate move is a data update, not a code change.

> For the report, confirm the current rate for the shop's actual product mix
> against the CBIC notifications rather than citing this file.

### Intra-state vs inter-state

The shop's state code is in `app_meta.shop_state_code` (27, Maharashtra). If a
customer's GSTIN says a different state, the bill switches to IGST
automatically. Walk-in counter sales are always intra-state → CGST + SGST.

---

## 5. Cart behaviour

| Action | Behaviour |
|---|---|
| **Add** | The same medicine at the same price merges into one line with the quantities added, rather than appearing twice. |
| **Remove** | Drops the line. Returns whether anything was removed. |
| **Change qty** | Setting the quantity to 0 removes the line. |
| **Line discount** | Percentage or flat rupees. Refused if it exceeds the line value. |
| **Bill discount** | Percentage or flat rupees. Refused if it exceeds the bill. Apportioned at pricing time. |
| **Short stock** | The cashier is told what is available and asked whether to bill that and record the rest as **unmet demand**. |

The cart holds no database connection and writes nothing. Stock moves only at
checkout.

---

## 6. Checkout is all-or-nothing

One transaction writes everything, in this order:

1. Plan every line against FEFO (earliest expiry first, expired lots skipped),
   with the batch rows locked. **If any line is short, the whole bill is
   refused** — the cashier gets a message naming the medicine and the quantity
   actually available, not a half-written invoice (check **H05**).
2. Insert `sales_transactions` + `sales_items` per batch allocation, decrement
   `medicine_batches`, write `stock_movements`.
3. Record unmet demand as a zero-quantity `sales_items` row.
4. Mint the invoice number with the counter row locked `FOR UPDATE`, so two
   counters cannot mint the same number. Format `BM/2026-27/00001`, on the
   Indian financial year.
5. Insert `bills` + `bill_items`.
6. Recompute the reorder recommendation for every medicine sold.

**Why a bill also writes a sale.** Demand history and forecasting read
`sales_items`. Had billing kept its own private record, every sale through the
counter would have been invisible to the forecasting side of the project.

### Cancelling

`cancel_bill()` puts the stock back with `RETURN_IN` movements, marks the bill
`CANCELLED` and sets the sale's channel to `COUNTER_CANCELLED` so demand
aggregation can exclude it. **The invoice is never deleted** — a ledger you can
delete from is not a ledger (check **H06**).

---

## 7. Unmet demand, again

The project's signature insight is that a stockout must not look like a quiet
week. Billing preserves it in two places:

* the customer asked for 10, we had 3 → 3 billed, **7 recorded as unmet**;
* the medicine was out entirely → nothing billed, the ask still recorded.

This feeds straight back into the forecast target (`demand = sold + unmet`), so
the reorder point rises for medicines that keep running out.

---

## 8. What is not built

Stated here rather than left to be discovered.

1. **No partial return / refund of a line.** You can cancel a whole bill; you
   cannot return two strips from a five-strip line. `customer_return()` in
   `stock_ops.py` handles the stock side, but it is not wired to a bill.
2. **No GSTR export.** The data needed for GSTR-1 (rate-wise taxable value and
   tax per invoice) is all stored, but nothing generates the return file.
3. **No e-invoicing / IRN.** Not required at this turnover, and out of scope.
4. **No credit-note numbering.** A cancellation is a cancellation, not a credit
   note, which is the stricter thing GST actually wants once a tax invoice has
   been issued.
5. **No barcode scanner input.** The search box takes typed text; a USB scanner
   that emits keystrokes would work today, but nothing is tested against one.
6. **Prices are not locked against a price list.** The cashier bills at the
   batch MRP, and nothing prevents editing the MRP of a medicine mid-day.

---

## 9. Checks that cover this

| ID | Check |
|---|---|
| H01 | GST is extracted from MRP, not added on top |
| H02 | A whole-bill discount is apportioned without rounding drift |
| H03 | Checkout deducts stock and links a sale |
| H04 | Stored invoice totals reconcile |
| H05 | Short stock is refused, never half-billed |
| H06 | Cancelling restores stock and keeps the record |

Plus `scripts/test_billing_math.py` (56 assertions, no database needed) and
`scripts/smoke_billing.py` (30 assertions, end-to-end against MySQL).
