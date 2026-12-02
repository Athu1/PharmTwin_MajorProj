# Development Status — PharmTwinAI

Update this file at the end of each major phase.

| ID | Feature | Status | Notes |
|----|---------|--------|-------|
| DOC-01 | Research / architecture / roadmap docs | **Completed** | 2026-09-28 |
| DOC-02 | Academic proposal PDF archived | **Blocked** | Not found in repo |
| DOC-03 | Decisions locked | **Completed** | `docs/decisions_locked.md` |
| DATA-01 | Bhagyashree raw export | **Blocked** | Using labeled synthetic (D3). Ingest adapter ready: `scripts/ingest_sales_export.py` (POS sales report xlsx; PII columns never read; default label `dev_synthetic`) |
| DATA-02 | DEV synthetic pipeline (Steps 1–5) | **Completed** | 3,000 stocked SKUs; must stay labeled SYNTHETIC. Seed shifts dates so history ends today (`--no-date-shift` to keep 2023–24). Known issue: `batches_fefo.csv` is a 2023 opening-stock snapshot (some lots expire before receipt) — fix needs Steps 1–5 rerun |
| DATA-03 | MySQL schema migration | **Completed** | `db/migrations/001_init_schema.sql` |
| DATA-04 | Seed MySQL from synthetic | **Completed** | Full catalog 253,973 + stocked 3,000 |
| INV-01 | Medicines / batches / movements UI+API | **Completed** | Add / **edit** medicines (name, form, unit, manufacturer, pack, MRP; unit locked while stock exists) and **batches** (batch no., mfg, expiry, qty with reason, cost) — singly or several at once (all-or-nothing), every change audited / remove working inventory; reference catalog immutable; removing a sold medicine is a soft delete (history kept); batches with sales cannot be deleted |
| DATA-05 | Originals snapshot | **Completed** | `data/originals/` + `scripts/snapshot_originals.py` |
| INV-02 | Sales / purchases / returns transactional | **Completed** | `services/stock_ops.py` + Stock page *Daily work*: FEFO sale (lost sales → `unmet_qty`), purchase receipt, customer / supplier returns, quantity correction with reason, expired write-off; DB CHECK stock ≥ 0 (migration 003); acceptance G01–G05. Purchase orders (PO → receive) still planned |
| TWIN-01 | Snapshot sync + stale detection | **Completed** | Live fingerprint in `services/twin.py`; Overview shows IN SYNC / STALE; *Refresh twin snapshot* button |
| TWIN-02 | What-if simulations (isolated) | **In progress** | Desktop Simulations: cached Step 4 + demand-shock what-if; live stock fingerprint checked |
| FC-01 | Intermittent baselines | **Completed (offline)** | Step 2 on 3k SKUs |
| FC-02 | Env LightGBM quantiles | **In progress** | 81k forecast rows in MySQL; desktop Forecasts page live. Benchmarked against XGBoost, random forest, Poisson GLM and a stacking blend (`scripts/run_benchmark.py`); see `docs/model_card.md` |
| REC-01 | Reorder / SS recommendations | **In progress** | 3k SS/ROP recommendations; action + on-hand recomputed live after every stock transaction (sellable, non-expired stock); Step 4 parameters not retrained |
| ALT-01 | Low-stock / expiry alerts | **In progress** | Live Alerts page from batches (expiry + low stock) |
| UI-01 | Desktop app (tkinter) | **In progress** | All core nav pages live |
| UI-02 | Flask web UI | **Deferred** | Desktop-first (D2) |
| SUB-01 | H1/AWaRe/CDSCO substitutes | **In progress** | Desktop Substitutes page wraps Step 5 + live stock; withheld candidates now listed with the reason they were blocked |
| FC-03 | Stockout-risk classifier + false-positive analysis | **Completed** | `scripts/run_step6.py`: LightGBM vs logistic regression, cost-based threshold choice, self-reported drift / fatigue warnings; see `docs/false_positives.md` |
| DATA-06 | Preprocessing design for sponsor data | **Completed (design)** | `docs/preprocessing.md`; priority 1 is populating `demand_coverage` |
| TEST-01 | Core acceptance suite | **Completed** | `scripts/run_demo_acceptance.py` + `docs/acceptance_checklist.md` (39 checks: A–G plus H01–H06 billing and I01–I02 backup) |
| BILL-01 | Counter billing (cart, GST, discounts, invoice) | **Completed** | `services/billing.py` + desktop *Counter billing* page: cart add / remove / change qty, per-line and whole-bill discounts (apportioned), GST **extracted from MRP** (CGST+SGST or IGST), round-off, printable invoice, customer records, bill cancellation that restores stock. Migration 004. Acceptance H01–H06; `scripts/test_billing_math.py` (56) and `scripts/smoke_billing.py` (30). See `docs/billing.md` |
| OPS-01 | Database backup and restore | **Completed** | `services/backup.py` + `scripts/backup_db.py`: verified mysqldump, mirror copies, retention (7 daily / 8 weekly), `backup_runs` log, Overview shows backup age, `--drill` restores into a scratch schema and refuses the live one. Off-site leg is configuration, not code. Acceptance I01–I02. See `docs/backup_strategy.md` |
| SCR-01 | Anemia screening MVP | **Gated** | Research placeholder only (D7=B) |
| SCR-02 | Other screening modules | **Requires approval** | D8 |

**Legend:** Completed · In progress · Planned · Blocked · Gated · Deferred
