"""TheAIQualisys seller GSTIN and settlement account details for customer emails."""

SELLER_GSTIN = "29CCTPC6405L1Z4"
SELLER_BANK_NAME = "Axis Bank"
SELLER_ACCOUNT_HOLDER = "Chandan N"
SELLER_ACCOUNT_NUMBER = "919010044064495"
SELLER_IFSC = "UTIB0001204"
SELLER_ACCOUNT_TYPE = "Savings A/c"
SELLER_UPI_ID = "7892007580@axisbank"


def seller_account_details_lines(*, gstin: str | None = None) -> list[str]:
    number = (gstin or "").strip().upper() or SELLER_GSTIN
    return [
        f"Bank Name: {SELLER_BANK_NAME}",
        f"Primary Account Holder: {SELLER_ACCOUNT_HOLDER}",
        f"Account Number: {SELLER_ACCOUNT_NUMBER}",
        f"IFSC Code: {SELLER_IFSC}",
        f"Account Type: {SELLER_ACCOUNT_TYPE}",
        f"UPI ID: {SELLER_UPI_ID}",
        f"GSTIN: {number}",
    ]


def seller_account_details_text(*, gstin: str | None = None) -> str:
    return "\n".join(seller_account_details_lines(gstin=gstin))


def _seller_bank_pick(seller: dict | None, key: str, default: str) -> str:
    if not isinstance(seller, dict):
        return default
    raw = seller.get(key)
    text = str(raw).strip() if raw is not None else ""
    return text or default


def seller_invoice_bank_lines(seller: dict | None = None) -> list[tuple[str, str]]:
    """Bank block printed on SaaS tax invoices (after tax amount, before declaration).

    Uses admin billing_settings when present on the seller snapshot; otherwise
    the hardcoded TheAIQualisys settlement account.
    """
    return [
        ("Bank Name", _seller_bank_pick(seller, "bank_name", SELLER_BANK_NAME)),
        ("Account Holder Name", _seller_bank_pick(seller, "bank_account_holder", SELLER_ACCOUNT_HOLDER)),
        ("Account Number", _seller_bank_pick(seller, "bank_account_number", SELLER_ACCOUNT_NUMBER)),
        ("IFSC Code", _seller_bank_pick(seller, "bank_ifsc", SELLER_IFSC)),
        ("UPI ID", _seller_bank_pick(seller, "bank_upi_id", SELLER_UPI_ID)),
    ]
