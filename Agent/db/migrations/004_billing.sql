-- Migration 004 — counter billing (cart, GST, discounts) and the backup bookkeeping.
--
-- Money model, stated once so the code and the schema agree:
--   * A retail pharmacy in India sells at MRP, and **MRP already includes GST**.
--     So tax is EXTRACTED from the line value, never added on top:
--         taxable = line_net / (1 + rate)      tax = line_net - taxable
--   * A discount reduces the taxable value, so it is applied BEFORE the split.
--   * Intra-state sale -> CGST + SGST (half each). Inter-state -> IGST.
--   * Every amount is DECIMAL. Money is never a float.
--
-- Stock is still owned by stock_movements / medicine_batches. A finalised bill
-- writes one sales_transactions row (so forecasting keeps working unchanged) and
-- links to it; bills/bill_items carry only the money.

-- ---------------------------------------------------------------- tax identity
ALTER TABLE medicines
  ADD COLUMN IF NOT EXISTS hsn_code VARCHAR(12) NULL COMMENT 'GST tariff heading, e.g. 3004';

ALTER TABLE medicines
  ADD COLUMN IF NOT EXISTS gst_rate DECIMAL(5,2) NOT NULL DEFAULT 5.00
  COMMENT 'Percent. Most medicines 5; notified life-saving drugs 0; some items 12/18.';

-- The MRP printed on the pack can differ between batches of the same medicine,
-- and the law says you bill the price printed on the pack you hand over.
ALTER TABLE medicine_batches
  ADD COLUMN IF NOT EXISTS unit_mrp DECIMAL(12,2) NULL
  COMMENT 'MRP printed on this batch. NULL falls back to medicines.unit_mrp.';

-- ---------------------------------------------------------------- customers
-- Deliberately minimal. Name and phone are optional: most counter sales are
-- walk-in and we do not want a patient database we did not need.
CREATE TABLE IF NOT EXISTS customers (
  customer_id   INT AUTO_INCREMENT PRIMARY KEY,
  name          VARCHAR(191) NOT NULL,
  phone         VARCHAR(20) NULL,
  gstin         VARCHAR(15) NULL COMMENT 'Only for B2B buyers who ask for input credit',
  state_code    CHAR(2) NULL COMMENT 'GST state code; decides CGST+SGST vs IGST',
  address_line  VARCHAR(255) NULL,
  is_active     BOOLEAN NOT NULL DEFAULT TRUE,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_customer_phone (phone),
  KEY idx_customer_name (name)
) ENGINE=InnoDB;

-- ---------------------------------------------------------------- bill numbering
-- One row per Indian financial year. Locked FOR UPDATE at checkout so two
-- counters can never mint the same invoice number.
CREATE TABLE IF NOT EXISTS bill_counters (
  fy_label  VARCHAR(9) PRIMARY KEY COMMENT 'e.g. 2026-27',
  last_no   INT NOT NULL DEFAULT 0
) ENGINE=InnoDB;

-- ---------------------------------------------------------------- bills
CREATE TABLE IF NOT EXISTS bills (
  bill_id             BIGINT AUTO_INCREMENT PRIMARY KEY,
  bill_no             VARCHAR(32) NOT NULL,
  customer_id         INT NULL,
  sale_id             BIGINT NULL COMMENT 'The sales_transactions row this bill created',
  billed_at           DATETIME NOT NULL,
  status              ENUM('FINAL','CANCELLED') NOT NULL DEFAULT 'FINAL',
  price_mode          ENUM('MRP_INCLUSIVE','TAX_EXCLUSIVE') NOT NULL DEFAULT 'MRP_INCLUSIVE',
  is_interstate       BOOLEAN NOT NULL DEFAULT FALSE,

  gross_amount        DECIMAL(12,2) NOT NULL DEFAULT 0 COMMENT 'Sum of qty x MRP, before any discount',
  line_discount_total DECIMAL(12,2) NOT NULL DEFAULT 0,
  bill_discount_amount DECIMAL(12,2) NOT NULL DEFAULT 0 COMMENT 'Whole-bill discount, apportioned across lines',
  discount_total      DECIMAL(12,2) NOT NULL DEFAULT 0,
  taxable_amount      DECIMAL(12,2) NOT NULL DEFAULT 0,
  cgst_amount         DECIMAL(12,2) NOT NULL DEFAULT 0,
  sgst_amount         DECIMAL(12,2) NOT NULL DEFAULT 0,
  igst_amount         DECIMAL(12,2) NOT NULL DEFAULT 0,
  tax_amount          DECIMAL(12,2) NOT NULL DEFAULT 0,
  round_off           DECIMAL(6,2) NOT NULL DEFAULT 0,
  net_payable         DECIMAL(12,2) NOT NULL DEFAULT 0,

  payment_mode        ENUM('CASH','UPI','CARD','CREDIT','SPLIT') NOT NULL DEFAULT 'CASH',
  amount_paid         DECIMAL(12,2) NOT NULL DEFAULT 0,
  notes               VARCHAR(255) NULL,
  source_system       ENUM('sponsor','dev_synthetic') NOT NULL DEFAULT 'dev_synthetic',
  created_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  cancelled_at        DATETIME NULL,
  cancel_reason       VARCHAR(255) NULL,

  UNIQUE KEY uq_bill_no (bill_no),
  KEY idx_bill_time (billed_at),
  KEY idx_bill_customer (customer_id),
  CONSTRAINT fk_bill_customer FOREIGN KEY (customer_id) REFERENCES customers(customer_id),
  CONSTRAINT fk_bill_sale FOREIGN KEY (sale_id) REFERENCES sales_transactions(sale_id)
) ENGINE=InnoDB;

-- One row per medicine on the printed invoice. A line may be served from several
-- batches; the batch split lives in sales_items/stock_movements, and batch_summary
-- carries the human-readable "B0006611 exp 2026-05-26 x10" the invoice must show.
CREATE TABLE IF NOT EXISTS bill_items (
  bill_item_id    BIGINT AUTO_INCREMENT PRIMARY KEY,
  bill_id         BIGINT NOT NULL,
  line_no         INT NOT NULL,
  medicine_id     INT NOT NULL,
  description     VARCHAR(512) NOT NULL COMMENT 'Name as printed, frozen at sale time',
  hsn_code        VARCHAR(12) NULL,
  gst_rate        DECIMAL(5,2) NOT NULL,
  qty             DECIMAL(12,3) NOT NULL,
  qty_unit        VARCHAR(16) NULL,
  unit_mrp        DECIMAL(12,2) NOT NULL,
  line_gross      DECIMAL(12,2) NOT NULL COMMENT 'qty x unit_mrp',
  discount_pct    DECIMAL(5,2) NOT NULL DEFAULT 0,
  discount_amount DECIMAL(12,2) NOT NULL DEFAULT 0 COMMENT 'Line discount + this line''s share of the bill discount',
  line_net        DECIMAL(12,2) NOT NULL COMMENT 'What the customer pays for this line, tax included',
  taxable_value   DECIMAL(12,2) NOT NULL,
  cgst            DECIMAL(12,2) NOT NULL DEFAULT 0,
  sgst            DECIMAL(12,2) NOT NULL DEFAULT 0,
  igst            DECIMAL(12,2) NOT NULL DEFAULT 0,
  batch_summary   VARCHAR(255) NULL,
  UNIQUE KEY uq_bill_line (bill_id, line_no),
  KEY idx_bi_med (medicine_id),
  CONSTRAINT fk_bi_bill FOREIGN KEY (bill_id) REFERENCES bills(bill_id),
  CONSTRAINT fk_bi_med FOREIGN KEY (medicine_id) REFERENCES medicines(medicine_id)
) ENGINE=InnoDB;

-- ---------------------------------------------------------------- backup log
-- A backup nobody checks is not a backup. Every run records its outcome, the
-- verification result and where the copies went, so the Overview page can say
-- "last good backup: 3 hours ago" instead of nothing.
CREATE TABLE IF NOT EXISTS backup_runs (
  backup_id      BIGINT AUTO_INCREMENT PRIMARY KEY,
  started_at     DATETIME NOT NULL,
  finished_at    DATETIME NULL,
  status         ENUM('RUNNING','OK','FAILED') NOT NULL DEFAULT 'RUNNING',
  kind           ENUM('MANUAL','SCHEDULED') NOT NULL DEFAULT 'MANUAL',
  file_path      VARCHAR(512) NULL,
  file_bytes     BIGINT NULL,
  sha256         CHAR(64) NULL,
  row_counts     TEXT NULL COMMENT 'JSON: rows per table at backup time, for restore verification',
  copies         VARCHAR(512) NULL COMMENT 'Where the copies went (second disk, off-site)',
  verified       BOOLEAN NOT NULL DEFAULT FALSE COMMENT 'Dump re-read and checksum matched',
  message        VARCHAR(512) NULL,
  KEY idx_backup_time (started_at)
) ENGINE=InnoDB;
