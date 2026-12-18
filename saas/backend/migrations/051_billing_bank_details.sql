-- Seller bank / UPI details on billing_settings (admin Billings → Settings).
-- Printed on SaaS tax invoices. Empty values fall back to seller_payment.py defaults.

ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS bank_name VARCHAR(128);
ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS bank_account_holder VARCHAR(255);
ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS bank_account_number VARCHAR(64);
ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS bank_ifsc VARCHAR(32);
ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS bank_upi_id VARCHAR(128);
