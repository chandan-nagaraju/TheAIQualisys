"""SaaS subscription invoices generated from verified billing_payments.

Does not change Payment Done / verify / reject. Invoice amounts come from the
payment row, not the client. GST split uses seller vs customer state codes from
billing_settings and companies.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.billing_payments import (
    STATUS_VERIFIED,
    create_admin_manual_payment,
    get_billing_payment,
    normalize_payment_method,
    payment_code_for,
    quote_payment,
    serialize_billing_payment,
)
from app.billing_period import period_label
from app.config import Settings, get_settings
from app.dates import billing_today
from app.models import BillingInvoice, BillingPayment, BillingSettings, Company, PlatformAdmin
from app.seller_payment import (
    SELLER_ACCOUNT_HOLDER,
    SELLER_ACCOUNT_NUMBER,
    SELLER_BANK_NAME,
    SELLER_IFSC,
    SELLER_UPI_ID,
    seller_invoice_bank_lines,
)

STATUS_GENERATED = "generated"
STATUS_CANCELLED = "cancelled"
TAX_CGST_SGST = "cgst_sgst"
TAX_IGST = "igst"

_MISSING_INVOICEABLE = "Invoice can only be generated after payment verification."
_DUPLICATE = "Invoice already generated for this payment."
SEAL_COMPANY = "TheAIQualisys"
SEAL_PLACE = "Bangalore-560090"
SEAL_INK = (176, 48, 48)
SAAS_SAC = "998315"
_LEGACY_SAAS_SAC = "998314"
_IST = timezone(timedelta(hours=5, minutes=30))


def saas_invoice_hsn(raw: Any = None) -> str:
    """SAC for SaaS FIR invoices. Legacy 998314 snapshots render as 998315."""
    hsn = str(raw or "").strip()
    if not hsn or hsn == _LEGACY_SAAS_SAC:
        return SAAS_SAC
    return hsn


def _signatory_short_name(full: str | None) -> str:
    parts = (full or "").strip().split()
    return parts[0] if parts else ""


def _ist_now() -> datetime:
    return datetime.now(_IST)


def _to_ist(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str) and raw.strip():
        text = raw.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            dt = _ist_now()
    else:
        dt = _ist_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_IST)
    return dt.astimezone(_IST)


def adobe_digital_sign_stamp(full_name: str | None, signed_at: Any = None) -> dict[str, str]:
    """Visual Adobe-style stamp from signatory name — no image URL, no crypto cert."""
    short = _signatory_short_name(full_name)
    dt = _to_ist(signed_at)
    return {
        "full_name": (full_name or "").strip(),
        "short_name": short,
        "by_line": f"Digitally signed by {short}" if short else "",
        "date_line": f"Date: {dt.strftime('%Y.%m.%d')}",
        "time_line": f"{dt.strftime('%H:%M:%S')} +05'30'",
        "iso": dt.isoformat(),
    }


def _money(value: Decimal | int | float | str) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _rate(value: Any) -> Decimal:
    return Decimal(str(value or 0))


def _norm_state_code(raw: str | None) -> str:
    return "".join(ch for ch in (raw or "") if ch.isalnum()).upper()


def _blank(raw: str | None) -> bool:
    return not (raw or "").strip()


def get_billing_settings(db: Session) -> BillingSettings:
    row = db.get(BillingSettings, 1)
    if row:
        return row
    row = BillingSettings(id=1, invoice_prefix="INV-", cgst_rate=9, sgst_rate=9, igst_rate=18)
    db.add(row)
    db.flush()
    return row


def serialize_billing_settings(row: BillingSettings) -> dict[str, Any]:
    return {
        "business_name": row.business_name,
        "business_address": row.business_address,
        "gstin": row.gstin,
        "state": row.state,
        "state_code": row.state_code,
        "email": row.email,
        "phone": row.phone,
        "logo_path": row.logo_path,
        "invoice_prefix": row.invoice_prefix or "INV-",
        "cgst_rate": float(row.cgst_rate) if row.cgst_rate is not None else 9,
        "sgst_rate": float(row.sgst_rate) if row.sgst_rate is not None else 9,
        "igst_rate": float(row.igst_rate) if row.igst_rate is not None else 18,
        "terms_notes": row.terms_notes,
        "authorised_signatory_name": row.authorised_signatory_name,
        "authorised_signatory_path": row.authorised_signatory_path,
        "bank_name": (getattr(row, "bank_name", None) or "").strip() or SELLER_BANK_NAME,
        "bank_account_holder": (getattr(row, "bank_account_holder", None) or "").strip() or SELLER_ACCOUNT_HOLDER,
        "bank_account_number": (getattr(row, "bank_account_number", None) or "").strip() or SELLER_ACCOUNT_NUMBER,
        "bank_ifsc": (getattr(row, "bank_ifsc", None) or "").strip() or SELLER_IFSC,
        "bank_upi_id": (getattr(row, "bank_upi_id", None) or "").strip() or SELLER_UPI_ID,
    }


def update_billing_settings(db: Session, body: dict[str, Any]) -> BillingSettings:
    row = get_billing_settings(db)
    allowed = {
        "business_name",
        "business_address",
        "gstin",
        "state",
        "state_code",
        "email",
        "phone",
        "logo_path",
        "invoice_prefix",
        "cgst_rate",
        "sgst_rate",
        "igst_rate",
        "terms_notes",
        "authorised_signatory_name",
        "authorised_signatory_path",
        "bank_name",
        "bank_account_holder",
        "bank_account_number",
        "bank_ifsc",
        "bank_upi_id",
    }
    for key, val in body.items():
        if key not in allowed:
            continue
        if key == "invoice_prefix" and val:
            setattr(row, key, str(val).strip()[:16] or "INV-")
        elif key in {"cgst_rate", "sgst_rate", "igst_rate"} and val is not None:
            setattr(row, key, _rate(val))
        elif key == "bank_ifsc" and val:
            setattr(row, key, str(val).strip().upper()[:32] or None)
        else:
            setattr(row, key, (str(val).strip() if isinstance(val, str) else val) or None)
    db.add(row)
    db.flush()
    return row


def generated_invoice_for_payment(db: Session, payment_id: int) -> BillingInvoice | None:
    return db.execute(
        select(BillingInvoice).where(
            BillingInvoice.payment_id == payment_id,
            BillingInvoice.status == STATUS_GENERATED,
        )
    ).scalar_one_or_none()


def invoice_counts(db: Session) -> dict[str, int]:
    rows = db.execute(select(BillingInvoice.status, func.count(BillingInvoice.id)).group_by(BillingInvoice.status)).all()
    counts = {"generated": 0, "cancelled": 0, "draft": 0}
    for status_val, n in rows:
        key = (status_val or "").lower()
        if key in counts:
            counts[key] += int(n)
    counts["total"] = sum(counts.values())
    return counts


def latest_billing_invoice_for_company(db: Session, company_id: int) -> BillingInvoice | None:
    """Most recent generated SaaS invoice for this tenant (previous invoice to re-send)."""
    return db.execute(
        select(BillingInvoice)
        .options(
            selectinload(BillingInvoice.payment).selectinload(BillingPayment.company).selectinload(Company.users),
            selectinload(BillingInvoice.payment).selectinload(BillingPayment.user),
            selectinload(BillingInvoice.company),
        )
        .where(
            BillingInvoice.company_id == company_id,
            BillingInvoice.status == STATUS_GENERATED,
        )
        .order_by(BillingInvoice.invoice_date.desc(), BillingInvoice.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def list_billing_invoices(db: Session, *, status_filter: str | None = None, limit: int = 500) -> list[BillingInvoice]:
    q = select(BillingInvoice).options(
        selectinload(BillingInvoice.payment).selectinload(BillingPayment.company),
        selectinload(BillingInvoice.payment).selectinload(BillingPayment.user),
        selectinload(BillingInvoice.company),
    )
    if status_filter:
        want = status_filter.strip().lower()
        if want not in {STATUS_GENERATED, STATUS_CANCELLED}:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid invoice status")
        q = q.where(BillingInvoice.status == want)
    q = q.order_by(BillingInvoice.id.desc()).limit(limit)
    return list(db.execute(q).scalars().all())


def get_billing_invoice(db: Session, invoice_id: int) -> BillingInvoice:
    row = db.execute(
        select(BillingInvoice)
        .options(
            selectinload(BillingInvoice.payment).selectinload(BillingPayment.company).selectinload(Company.users),
            selectinload(BillingInvoice.payment).selectinload(BillingPayment.user),
            selectinload(BillingInvoice.company),
        )
        .where(BillingInvoice.id == invoice_id)
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    return row


def _next_invoice_number(db: Session, prefix: str) -> str:
    prefix = (prefix or "INV-").strip() or "INV-"
    last = db.execute(select(func.max(BillingInvoice.id))).scalar_one()
    n = int(last or 0) + 1
    for _ in range(20):
        code = f"{prefix}{n:05d}"
        exists = db.execute(select(BillingInvoice.id).where(BillingInvoice.invoice_number == code)).scalar_one_or_none()
        if not exists:
            return code
        n += 1
    raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Could not allocate invoice number")


def _try_delete_invoice_pdfs(paths: list[str | None]) -> None:
    try:
        from app.s3_assets import delete_s3_object, s3_assets_configured

        app_settings = get_settings()
        if not s3_assets_configured(app_settings):
            return
        for path in paths:
            key = (path or "").strip()
            if key.startswith("invoices/") and key.endswith(".pdf"):
                try:
                    delete_s3_object(app_settings, key)
                except Exception:
                    continue
    except Exception:
        return


def _reset_invoice_id_sequence(db: Session) -> None:
    try:
        bind = db.get_bind()
        dialect = getattr(getattr(bind, "dialect", None), "name", "") or ""
    except Exception:
        return
    try:
        if dialect == "postgresql":
            db.execute(text("ALTER SEQUENCE IF EXISTS billing_invoices_id_seq RESTART WITH 1"))
        elif dialect == "sqlite":
            db.execute(text("DELETE FROM sqlite_sequence WHERE name = 'billing_invoices'"))
    except Exception:
        return


def delete_billing_invoice(db: Session, invoice_id: int) -> dict[str, int | str]:
    """Delete one SaaS tax invoice. The verified payment is kept so it can be invoiced again."""
    row = get_billing_invoice(db, invoice_id)
    number = row.invoice_number
    path = row.pdf_path
    db.delete(row)
    db.flush()
    _try_delete_invoice_pdfs([path])
    return {"deleted_count": 1, "invoice_number": number}


def purge_all_billing_invoices(db: Session) -> dict[str, int]:
    """Delete every SaaS tax invoice so numbering can restart at INV-00001.

    Verified payments and subscriptions are left unchanged.
    """
    paths = list(db.execute(select(BillingInvoice.pdf_path)).scalars().all())
    result = db.execute(delete(BillingInvoice))
    deleted = int(result.rowcount or 0)
    if deleted <= 0:
        deleted = len(paths)
    _try_delete_invoice_pdfs(paths)
    _reset_invoice_id_sequence(db)
    db.flush()
    return {"deleted_count": deleted}


def _seller_gaps(settings: BillingSettings) -> list[str]:
    missing: list[str] = []
    if _blank(settings.business_name):
        missing.append("seller business name")
    if _blank(settings.business_address):
        missing.append("seller business address")
    if _blank(settings.gstin):
        missing.append("seller GSTIN")
    if _blank(settings.state) or _blank(settings.state_code):
        missing.append("seller state / state code")
    return missing


def _customer_gaps(company: Company | None) -> list[str]:
    if company is None:
        return ["customer company"]
    missing: list[str] = []
    if _blank(company.company_name):
        missing.append("customer company name")
    if _blank(company.billing_state) or _blank(company.billing_state_code):
        missing.append("customer billing state / state code")
    return missing


def compute_tax(*, taxable: Decimal, seller_state_code: str, customer_state_code: str, settings: BillingSettings) -> dict[str, Any]:
    cgst_rate = _rate(settings.cgst_rate)
    sgst_rate = _rate(settings.sgst_rate)
    igst_rate = _rate(settings.igst_rate)
    if _norm_state_code(seller_state_code) == _norm_state_code(customer_state_code):
        cgst = _money(taxable * cgst_rate / Decimal(100))
        sgst = _money(taxable * sgst_rate / Decimal(100))
        igst = _money(0)
        mode = TAX_CGST_SGST
    else:
        cgst = _money(0)
        sgst = _money(0)
        igst = _money(taxable * igst_rate / Decimal(100))
        mode = TAX_IGST
    total_tax = _money(cgst + sgst + igst)
    return {
        "tax_mode": mode,
        "cgst_rate": cgst_rate,
        "sgst_rate": sgst_rate,
        "igst_rate": igst_rate,
        "cgst": cgst,
        "sgst": sgst,
        "igst": igst,
        "total_tax": total_tax,
        "grand_total": _money(taxable + total_tax),
    }


def _line_description(payment: BillingPayment) -> str:
    module = payment.module_label or payment.module_key or "FIR"
    plan = payment.plan_name or "Plan"
    period = period_label(payment.billing_period or "MONTHLY")
    return f"{module} - {plan} Plan - {period} Subscription"


def preview_invoice(db: Session, *, payment_id: int, payment_method: str | None = None) -> dict[str, Any]:
    payment = get_billing_payment(db, payment_id)
    st = payment.status if payment.status != "pending" else "pending_verification"
    if st != STATUS_VERIFIED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_MISSING_INVOICEABLE)
    existing = generated_invoice_for_payment(db, payment.id)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_DUPLICATE,
            headers={"X-Invoice-Id": str(existing.id)},
        )
    if payment.amount_inr is None or int(payment.amount_inr) <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Payment amount is invalid")
    if payment.subscription_start_date is None or payment.subscription_end_date is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Subscription dates are missing on this payment. Verify the payment first.",
        )
    if payment.subscription_end_date < payment.subscription_start_date:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Subscription dates are invalid")

    settings = get_billing_settings(db)
    company = payment.company
    missing = _seller_gaps(settings) + _customer_gaps(company)
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot generate invoice. Missing: " + ", ".join(missing) + ".",
        )

    method = normalize_payment_method(payment_method, required=False) or payment.payment_method

    taxable = _money(payment.amount_inr)
    snap = payment.pricing_snapshot if isinstance(payment.pricing_snapshot, dict) else {}
    if snap.get("gst_inclusive") and snap.get("taxable_amount_inr") is not None:
        taxable = _money(snap["taxable_amount_inr"])
    elif snap.get("gst_inclusive"):
        taxable = _money(Decimal(str(payment.amount_inr)) / Decimal("1.18"))
    tax = compute_tax(
        taxable=taxable,
        seller_state_code=settings.state_code or "",
        customer_state_code=company.billing_state_code or "",
        settings=settings,
    )
    user = payment.user
    if user is None and company and company.users:
        user = sorted(company.users, key=lambda u: u.id)[0]
    period = payment.billing_period or "MONTHLY"
    invoice_date = billing_today()
    signed = adobe_digital_sign_stamp(
        settings.authorised_signatory_name,
        payment.verified_at or _ist_now(),
    )
    return {
        "payment_id": payment.id,
        "payment_code": payment.payment_code or payment_code_for(payment.id),
        "payment_method": method,
        "payment_reference": payment.reference_note or payment.payment_code,
        "payment_verified_at": payment.verified_at.isoformat() if payment.verified_at else None,
        "customer_name": payment.customer_name_snapshot or (user.name if user and user.name else None) or (company.company_name if company else None),
        "company_id": payment.company_id,
        "company_name": payment.company_name_snapshot or (company.company_name if company else None),
        "email": payment.email_snapshot or (user.email if user else None),
        "phone": company.phone if company else None,
        "billing_address": company.billing_address if company else None,
        "city": company.billing_city if company else None,
        "state": company.billing_state if company else None,
        "state_code": company.billing_state_code if company else None,
        "pincode": company.billing_pincode if company else None,
        "gstin": company.gstin if company else None,
        "module_key": payment.module_key,
        "module_name": payment.module_label or payment.module_key,
        "plan_name": payment.plan_name,
        "plan_id": (payment.pricing_snapshot or {}).get("catalog_id") if isinstance(payment.pricing_snapshot, dict) else None,
        "billing_period": period,
        "billing_period_label": period_label(period),
        "subscription_start_date": payment.subscription_start_date.isoformat(),
        "subscription_end_date": payment.subscription_end_date.isoformat(),
        "invoice_date": invoice_date.isoformat(),
        "line_description": _line_description(payment),
        "quantity": 1,
        "rate": float(taxable),
        "subtotal": float(taxable),
        "taxable_amount": float(taxable),
        "cgst": float(tax["cgst"]),
        "sgst": float(tax["sgst"]),
        "igst": float(tax["igst"]),
        "total_tax": float(tax["total_tax"]),
        "grand_total": float(tax["grand_total"]),
        "currency": payment.currency or "INR",
        "tax_mode": tax["tax_mode"],
        "cgst_rate": float(tax["cgst_rate"]),
        "sgst_rate": float(tax["sgst_rate"]),
        "igst_rate": float(tax["igst_rate"]),
        "seller": serialize_billing_settings(settings),
        "vendor_code": company.vendor_code if company else None,
        "hsn_sac": SAAS_SAC,
        "uom": "Nos",
        "digitally_signed_at": signed["iso"],
        "digital_signatory": signed,
    }


def generate_invoice(
    db: Session,
    *,
    payment_id: int,
    settings_app: Settings | None = None,
    payment_method: str | None = None,
    invoice_date: date | None = None,
) -> BillingInvoice:
    preview = preview_invoice(db, payment_id=payment_id, payment_method=payment_method)
    payment = get_billing_payment(db, payment_id)
    if invoice_date is not None:
        preview["invoice_date"] = invoice_date.isoformat()
    method = preview.get("payment_method")
    if method and payment.payment_method != method:
        payment.payment_method = method
        db.add(payment)
    settings = get_billing_settings(db)
    prefix = settings.invoice_prefix or "INV-"
    number = _next_invoice_number(db, prefix)
    invoice_date = date.fromisoformat(preview["invoice_date"])
    row = BillingInvoice(
        invoice_number=number,
        payment_id=payment.id,
        company_id=payment.company_id,
        user_id=payment.user_id,
        module_key=payment.module_key,
        module_name=preview["module_name"],
        plan_name=payment.plan_name,
        billing_period=payment.billing_period,
        invoice_date=invoice_date,
        subscription_start_date=payment.subscription_start_date,
        subscription_end_date=payment.subscription_end_date,
        subtotal=preview["subtotal"],
        taxable_amount=preview["taxable_amount"],
        cgst=preview["cgst"],
        sgst=preview["sgst"],
        igst=preview["igst"],
        total_tax=preview["total_tax"],
        grand_total=preview["grand_total"],
        currency=preview["currency"],
        tax_mode=preview["tax_mode"],
        cgst_rate=preview["cgst_rate"],
        sgst_rate=preview["sgst_rate"],
        igst_rate=preview["igst_rate"],
        status=STATUS_GENERATED,
        line_description=preview["line_description"],
        snapshot=preview,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        existing = generated_invoice_for_payment(db, payment_id)
        if existing:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_DUPLICATE) from exc
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Invoice number already used") from exc

    pdf_bytes = render_invoice_pdf(serialize_billing_invoice(row, db=db))
    row.pdf_path = _store_pdf(row, pdf_bytes, settings_app or get_settings())
    db.add(row)
    db.flush()
    return row


def _parse_invoice_date(raw: str | None, *, field: str = "Invoice date") -> date | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field} must be YYYY-MM-DD",
        )


def _get_company_for_manual_invoice(db: Session, company_id: int) -> Company:
    row = db.execute(
        select(Company).options(selectinload(Company.users)).where(Company.id == company_id)
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    return row


def preview_manual_invoice(
    db: Session,
    *,
    company_id: int,
    plan_type: str,
    billing_period: str,
    payment_method: str,
    module_key: str = "fir",
    invoice_date: str | None = None,
    subscription_start_date: str | None = None,
    subscription_end_date: str | None = None,
) -> dict[str, Any]:
    company = _get_company_for_manual_invoice(db, company_id)
    settings = get_billing_settings(db)
    missing = _seller_gaps(settings) + _customer_gaps(company)
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot generate invoice. Missing: " + ", ".join(missing) + ".",
        )
    method = normalize_payment_method(payment_method)
    quote = quote_payment(db, module_key=module_key or "fir", plan_type=plan_type, billing_period_raw=billing_period)
    taxable = _money(quote["taxable_amount_inr"])
    tax = compute_tax(
        taxable=taxable,
        seller_state_code=settings.state_code or "",
        customer_state_code=company.billing_state_code or "",
        settings=settings,
    )
    user = sorted(company.users, key=lambda u: u.id)[0] if company.users else None
    dated = _parse_invoice_date(invoice_date) or billing_today()
    start = _parse_invoice_date(subscription_start_date, field="Terms of delivery start")
    end = _parse_invoice_date(subscription_end_date, field="Terms of delivery end")
    if start is None or end is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select terms of delivery start and end dates.",
        )
    if end < start:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Terms of delivery end cannot be before start.",
        )
    signed = adobe_digital_sign_stamp(settings.authorised_signatory_name, _ist_now())
    return {
        "payment_id": 0,
        "payment_code": "(assigned on generate)",
        "payment_method": method,
        "payment_reference": None,
        "payment_verified_at": None,
        "customer_name": (user.name if user and user.name else None) or company.company_name,
        "company_id": company.id,
        "company_name": company.company_name,
        "email": user.email if user else None,
        "phone": company.phone,
        "billing_address": company.billing_address,
        "city": company.billing_city,
        "state": company.billing_state,
        "state_code": company.billing_state_code,
        "pincode": company.billing_pincode,
        "gstin": company.gstin,
        "module_key": quote["module_key"],
        "module_name": quote["module_label"],
        "plan_name": quote["plan_name"],
        "plan_id": quote.get("catalog_id"),
        "billing_period": quote["billing_period"],
        "billing_period_label": quote["billing_period_label"],
        "subscription_start_date": start.isoformat(),
        "subscription_end_date": end.isoformat(),
        "invoice_date": dated.isoformat(),
        "line_description": f"{quote['module_label']} - {quote['plan_name']} Plan - {quote['billing_period_label']} Subscription",
        "quantity": 1,
        "rate": float(taxable),
        "subtotal": float(taxable),
        "taxable_amount": float(taxable),
        "cgst": float(tax["cgst"]),
        "sgst": float(tax["sgst"]),
        "igst": float(tax["igst"]),
        "total_tax": float(tax["total_tax"]),
        "grand_total": float(tax["grand_total"]),
        "currency": "INR",
        "tax_mode": tax["tax_mode"],
        "cgst_rate": float(tax["cgst_rate"]),
        "sgst_rate": float(tax["sgst_rate"]),
        "igst_rate": float(tax["igst_rate"]),
        "seller": serialize_billing_settings(settings),
        "vendor_code": company.vendor_code,
        "hsn_sac": SAAS_SAC,
        "uom": "Nos",
        "digitally_signed_at": signed["iso"],
        "digital_signatory": signed,
    }


def generate_manual_invoice(
    db: Session,
    *,
    admin: PlatformAdmin,
    company_id: int,
    plan_type: str,
    billing_period: str,
    payment_method: str,
    module_key: str = "fir",
    invoice_date: str | None = None,
    subscription_start_date: str | None = None,
    subscription_end_date: str | None = None,
    settings_app: Settings | None = None,
) -> BillingInvoice:
    preview = preview_manual_invoice(
        db,
        company_id=company_id,
        plan_type=plan_type,
        billing_period=billing_period,
        payment_method=payment_method,
        module_key=module_key,
        invoice_date=invoice_date,
        subscription_start_date=subscription_start_date,
        subscription_end_date=subscription_end_date,
    )
    company = _get_company_for_manual_invoice(db, company_id)
    dated = date.fromisoformat(preview["invoice_date"])
    start = date.fromisoformat(preview["subscription_start_date"])
    end = date.fromisoformat(preview["subscription_end_date"])
    payment = create_admin_manual_payment(
        db,
        admin=admin,
        company=company,
        plan_type=plan_type,
        billing_period_raw=billing_period,
        payment_method_raw=payment_method,
        module_key=module_key or "fir",
        invoice_date=dated,
        subscription_start=start,
        subscription_end=end,
    )
    return generate_invoice(db, payment_id=payment.id, settings_app=settings_app, invoice_date=dated)


def _store_pdf(row: BillingInvoice, pdf_bytes: bytes, app_settings: Settings) -> str | None:
    year = row.invoice_date.year if row.invoice_date else billing_today().year
    key = f"invoices/{year}/{row.invoice_number}.pdf"
    try:
        from app.s3_assets import s3_assets_configured, _s3_client

        if s3_assets_configured(app_settings) and app_settings.s3_bucket_name:
            client = _s3_client(app_settings)
            client.put_object(
                Bucket=app_settings.s3_bucket_name,
                Key=key,
                Body=pdf_bytes,
                ContentType="application/pdf",
            )
            return key
    except Exception:
        return key
    return key


def serialize_billing_invoice(row: BillingInvoice, *, db: Session | None = None) -> dict[str, Any]:
    snap = row.snapshot if isinstance(row.snapshot, dict) else {}
    hsn = saas_invoice_hsn(snap.get("hsn_sac"))
    if isinstance(row.snapshot, dict) and snap.get("hsn_sac") != hsn:
        row.snapshot = {**snap, "hsn_sac": hsn}
        snap = row.snapshot
    payment = row.payment
    company = row.company or (payment.company if payment else None)
    pay = serialize_billing_payment(payment) if payment else {}
    return {
        "id": row.id,
        "invoice_id": row.invoice_number,
        "invoice_number": row.invoice_number,
        "payment_id": row.payment_id,
        "payment_code": pay.get("payment_code") or (payment_code_for(row.payment_id) if row.payment_id else None),
        "customer_id": pay.get("customer_id") or row.user_id,
        "company_id": row.company_id,
        "user_id": row.user_id,
        "module_id": snap.get("plan_id"),
        "module_key": row.module_key,
        "module_name": row.module_name,
        "plan_id": snap.get("plan_id"),
        "plan_name": row.plan_name,
        "billing_period": row.billing_period,
        "billing_period_label": period_label(row.billing_period or "MONTHLY"),
        "invoice_date": row.invoice_date.isoformat() if row.invoice_date else None,
        "subscription_start_date": row.subscription_start_date.isoformat() if row.subscription_start_date else None,
        "subscription_end_date": row.subscription_end_date.isoformat() if row.subscription_end_date else None,
        "subtotal": float(row.subtotal),
        "taxable_amount": float(row.taxable_amount),
        "cgst": float(row.cgst),
        "sgst": float(row.sgst),
        "igst": float(row.igst),
        "total_tax": float(row.total_tax),
        "grand_total": float(row.grand_total),
        "currency": row.currency,
        "tax_mode": row.tax_mode,
        "cgst_rate": float(row.cgst_rate) if row.cgst_rate is not None else None,
        "sgst_rate": float(row.sgst_rate) if row.sgst_rate is not None else None,
        "igst_rate": float(row.igst_rate) if row.igst_rate is not None else None,
        "status": row.status,
        "pdf_path": row.pdf_path,
        "line_description": row.line_description,
        "customer_name": snap.get("customer_name") or pay.get("customer_name"),
        "company_name": snap.get("company_name") or (company.company_name if company else None),
        "email": snap.get("email") or pay.get("email"),
        "phone": snap.get("phone") or pay.get("phone"),
        "billing_address": snap.get("billing_address"),
        "city": snap.get("city"),
        "state": snap.get("state"),
        "state_code": snap.get("state_code"),
        "pincode": snap.get("pincode"),
        "gstin": snap.get("gstin"),
        "payment_method": snap.get("payment_method") or pay.get("payment_method"),
        "payment_reference": snap.get("payment_reference") or pay.get("reference_note"),
        "payment_verified_at": snap.get("payment_verified_at") or pay.get("payment_verified_at"),
        "seller": snap.get("seller"),
        "quantity": snap.get("quantity") or 1,
        "rate": snap.get("rate") if snap.get("rate") is not None else float(row.subtotal),
        "terms_notes": (snap.get("seller") or {}).get("terms_notes") if isinstance(snap.get("seller"), dict) else None,
        "vendor_code": snap.get("vendor_code") or (company.vendor_code if company else None),
        "hsn_sac": saas_invoice_hsn(snap.get("hsn_sac")),
        "uom": snap.get("uom") or "Nos",
        "digitally_signed_at": snap.get("digitally_signed_at"),
        "digital_signatory": snap.get("digital_signatory")
        or adobe_digital_sign_stamp(
            (snap.get("seller") or {}).get("authorised_signatory_name") if isinstance(snap.get("seller"), dict) else None,
            snap.get("digitally_signed_at") or snap.get("payment_verified_at"),
        ),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "invoice_accounts_email": getattr(company, "invoice_accounts_email", None) if company else None,
        "invoice_cc_emails": list(getattr(company, "invoice_cc_emails", None) or []) if company else [],
    }


def _invoice_mail_date(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    text = str(raw)
    try:
        return date.fromisoformat(text[:10]).strftime("%d-%b-%Y")
    except ValueError:
        return text[:12]


def _invoice_mail_month(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    try:
        return date.fromisoformat(str(raw)[:10]).strftime("%B %Y")
    except ValueError:
        return ""


def invoice_email_body(data: dict[str, Any], *, invoice_number: str) -> tuple[str, str]:
    from html import escape

    amount = _indian_comma(data.get("grand_total"))
    cycle = (data.get("billing_period_label") or data.get("billing_period") or "").strip()
    start = _invoice_mail_date(data.get("subscription_start_date"))
    end = _invoice_mail_date(data.get("subscription_end_date"))
    month = _invoice_mail_month(data.get("invoice_date") or data.get("subscription_start_date"))
    month_clause = f" for the month of {month}" if month else ""
    details: list[str] = [f"Invoice Amount: INR {amount}"]
    if cycle:
        details.append(f"Billing Cycle: {cycle}")
    if start and end:
        details.append(f"Subscription Period: {start} to {end}")
    text = (
        "Dear Customer,\n\n"
        f"Please find attached the Payment Invoice {invoice_number} for your subscription with "
        f"TheAIQualisys{month_clause}.\n\n"
        "Invoice Details:\n"
        + "".join(f"- {line}\n" for line in details)
        + "\nKindly keep the attached invoice for your accounting and records.\n\n"
        "For any billing-related queries or assistance, please reply to this email.\n\n"
        "Regards,\n"
        "Team TheAIQualisys\n"
    )
    inv = escape(invoice_number)
    month_html = f" for the month of <strong>{escape(month)}</strong>" if month else ""
    detail_html = "".join(
        f"<li><strong>{escape(line.split(': ', 1)[0])}:</strong> {escape(line.split(': ', 1)[1])}</li>" for line in details
    )
    html = (
        "<p>Dear Customer,</p>"
        f"<p>Please find attached the <strong>Payment Invoice {inv}</strong> for your subscription with "
        f"<strong>TheAIQualisys</strong>{month_html}.</p>"
        "<p><strong>Invoice Details:</strong></p>"
        f"<ul>{detail_html}</ul>"
        "<p>Kindly keep the attached invoice for your accounting and records.</p>"
        "<p>For any billing-related queries or assistance, please reply to this email.</p>"
        "<p>Regards,<br /><strong>Team TheAIQualisys</strong></p>"
    )
    return text, html


def email_invoice(db: Session, invoice_id: int, *, settings_app: Settings | None = None) -> dict[str, Any]:
    from app.email_util import is_email_configured, send_email_with_pdf_attachment
    from app.invoice_mail import normalize_cc_emails, normalize_invoice_email

    row = get_billing_invoice(db, invoice_id)
    cid = getattr(row, "company_id", None)
    company = db.get(Company, cid) if cid else None
    if company is None:
        company = row.company or (row.payment.company if row.payment else None)
    to_email = normalize_invoice_email(getattr(company, "invoice_accounts_email", None) if company else None)
    if not to_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Save the accounts email on the company (Profile or Admin company) before emailing the invoice.",
        )
    cc = normalize_cc_emails(
        getattr(company, "invoice_cc_emails", None) if company else None,
        exclude=to_email,
    )
    app_settings = settings_app or get_settings()
    if not is_email_configured(app_settings):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email is not configured (Resend or SMTP + EMAIL_FROM).",
        )
    data = serialize_billing_invoice(row, db=db)
    pdf_bytes = render_invoice_pdf(data)
    number = row.invoice_number
    filename = f"{number}.pdf"
    subject = f"Payment Invoice {number} — TheAIQualisys"
    text, html = invoice_email_body(data, invoice_number=number)
    try:
        send_email_with_pdf_attachment(
            app_settings,
            to_email=to_email,
            cc=cc,
            subject=subject,
            text=text,
            html=html,
            filename=filename,
            pdf_bytes=pdf_bytes,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to send invoice email: {exc}",
        ) from exc
    return {
        "ok": True,
        "to": to_email,
        "cc": cc,
        "invoice_number": number,
        "filename": filename,
    }


_ONES = (
    "",
    "One",
    "Two",
    "Three",
    "Four",
    "Five",
    "Six",
    "Seven",
    "Eight",
    "Nine",
    "Ten",
    "Eleven",
    "Twelve",
    "Thirteen",
    "Fourteen",
    "Fifteen",
    "Sixteen",
    "Seventeen",
    "Eighteen",
    "Nineteen",
)
_TENS = ("", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety")


def _pdf_text(value: Any) -> str:
    s = str(value or "")
    return (
        s.replace("\u2014", "-")
        .replace("\u2013", "-")
        .replace("₹", "Rs. ")
        .encode("latin-1", "replace")
        .decode("latin-1")
    )


def _display_date(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    text = str(raw)
    try:
        d = date.fromisoformat(text[:10])
        return d.strftime("%d-%b-%y")
    except ValueError:
        return text[:12]


def _indian_comma(value: Any) -> str:
    n = _money(value or 0)
    sign = "-" if n < 0 else ""
    n = abs(n)
    rupees, paise = f"{n:.2f}".split(".")
    if len(rupees) <= 3:
        body = rupees
    else:
        last3 = rupees[-3:]
        rest = rupees[:-3]
        groups: list[str] = []
        while rest:
            groups.append(rest[-2:])
            rest = rest[:-2]
        body = ",".join([*reversed(groups), last3])
    return f"{sign}{body}.{paise}"


def _two_digit_words(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    return f"{_TENS[tens]} {_ONES[ones]}".strip()


def _amount_in_words(value: Any) -> str:
    n = _money(value or 0)
    rupees = int(n)
    paise = int((n - rupees) * 100)
    if rupees == 0:
        words = "Zero"
    else:
        crore, rem = divmod(rupees, 10000000)
        lakh, rem = divmod(rem, 100000)
        thousand, rem = divmod(rem, 1000)
        hundred, rem = divmod(rem, 100)
        parts: list[str] = []
        if crore:
            parts.append(f"{_two_digit_words(crore)} Crore")
        if lakh:
            parts.append(f"{_two_digit_words(lakh)} Lakh")
        if thousand:
            parts.append(f"{_two_digit_words(thousand)} Thousand")
        if hundred:
            parts.append(f"{_ONES[hundred]} Hundred")
        if rem:
            parts.append(_two_digit_words(rem))
        words = " ".join(parts)
    result = f"Indian Rupees {words}"
    if paise:
        result += f" and {_two_digit_words(paise)} Paise"
    return result + " Only"


def _inr(value: Any) -> str:
    return _indian_comma(value)


def _party_lines(data: dict[str, Any], *, seller: bool = False) -> list[str]:
    if seller:
        s = data.get("seller") or {}
        name = s.get("business_name") or "TheAIQualisys"
        legal = (s.get("legal_business_name") or "").strip()
        addr = s.get("business_address") or ", ".join(
            p for p in (s.get("address_line1"), s.get("address_line2"), s.get("city"), s.get("pincode")) if p
        )
        lines = [name]
        if legal and legal != name:
            lines.append(legal)
        if addr:
            lines.append(str(addr))
        lines.append(f"GSTIN/UIN: {s.get('gstin') or '-'}")
        lines.append(f"State Name : {s.get('state') or '-'} , Code : {s.get('state_code') or '-'}")
        if s.get("email") or s.get("phone"):
            lines.append(f"E-Mail : {s.get('email') or '-'}  Ph: {s.get('phone') or '-'}")
        return [str(x) for x in lines if x]
    name = data.get("company_name") or data.get("customer_name") or ""
    addr_bits = [data.get("billing_address"), data.get("city"), data.get("pincode")]
    lines = [name]
    addr = ", ".join(str(p) for p in addr_bits if p)
    if addr:
        lines.append(addr)
    lines.append(f"GSTIN/UIN : {data.get('gstin') or '-'}")
    lines.append(f"State Name : {data.get('state') or '-'} , Code : {data.get('state_code') or '-'}")
    return [str(x) for x in lines if x]


def _seal_arc_text(
    pdf,
    text: str,
    *,
    cx: float,
    cy: float,
    radius: float,
    center_deg: float,
    size: float,
) -> None:
    """Draw text on a circle. Letters stay upright so top and bottom read the same way."""
    raw = _pdf_text(text)
    if not raw:
        return
    pdf.set_font("Times", "B", size)
    widths = [pdf.get_string_width(ch) or 0.9 for ch in raw]
    tracking = 0.18
    total = sum(widths) + tracking * max(len(raw) - 1, 0)
    span_deg = math.degrees(total / max(radius, 0.1))
    # Top arc (north) and bottom arc (south) run opposite ways so both read left-to-right.
    if 0 < center_deg < 180:
        start = math.radians(center_deg + span_deg / 2)
        end = math.radians(center_deg - span_deg / 2)
    else:
        start = math.radians(center_deg - span_deg / 2)
        end = math.radians(center_deg + span_deg / 2)
    cursor = 0.0
    for ch, wch in zip(raw, widths, strict=True):
        frac = (cursor + wch / 2) / total
        theta = start + (end - start) * frac
        x = cx + radius * math.cos(theta)
        y = cy - radius * math.sin(theta)
        pdf.set_xy(x - wch / 2, y - size * 0.32)
        pdf.cell(wch, size * 0.55, ch, align="C")
        cursor += wch + tracking


def _draw_company_seal(pdf, *, cx: float, cy: float, radius: float = 11.6, center_name: str = "") -> None:
    """Two-ring company seal with name in the inner circle."""
    r, g, b = SEAL_INK
    pdf.set_draw_color(r, g, b)
    pdf.set_text_color(r, g, b)
    pdf.set_line_width(0.55)
    outer = radius * 2
    pdf.ellipse(cx - radius, cy - radius, outer, outer, style="D")
    inner_r = radius * 0.58
    pdf.set_line_width(0.42)
    pdf.ellipse(cx - inner_r, cy - inner_r, inner_r * 2, inner_r * 2, style="D")
    band_r = (radius + inner_r) / 2 + 0.2
    _seal_arc_text(
        pdf,
        SEAL_COMPANY,
        cx=cx,
        cy=cy,
        radius=band_r,
        center_deg=90,
        size=max(4.4, radius * 0.42),
    )
    _seal_arc_text(
        pdf,
        SEAL_PLACE,
        cx=cx,
        cy=cy,
        radius=band_r,
        center_deg=270,
        size=max(3.6, radius * 0.34),
    )
    name = _pdf_text(center_name)
    if name:
        max_w = inner_r * 1.75
        size = min(9.0, radius * 0.62)
        pdf.set_font("Times", "BI", size)
        while size > 4.2 and pdf.get_string_width(name) > max_w:
            size -= 0.4
            pdf.set_font("Times", "BI", size)
        pdf.set_xy(cx - inner_r, cy - size * 0.38)
        pdf.cell(inner_r * 2, size * 0.72, name, align="C")
    pdf.set_draw_color(0, 0, 0)
    pdf.set_text_color(0, 0, 0)
    pdf.set_fill_color(0, 0, 0)
    pdf.set_line_width(0.2)


def _draw_digital_signatory(
    pdf,
    put,
    *,
    x: float,
    y: float,
    w: float,
    h: float,
    seller_name: str,
    stamp: dict[str, str],
    include_stamp: bool = True,
) -> None:
    put(x + 1.5, y + 1, w - 3, 4, f"for {seller_name}", bold=True, size=7, align="R")
    if include_stamp:
        short = stamp.get("short_name") or ""
        center_name = (stamp.get("full_name") or short or "").strip()
        seal_r = 11.2
        cx = x + w / 2
        cy = y + 16.2
        _draw_company_seal(pdf, cx=cx, cy=cy, radius=seal_r, center_name=center_name)
        if short:
            pdf.set_font("Helvetica", "", 5.5)
            pdf.set_text_color(0, 0, 0)
            lines = [stamp.get("by_line") or "", stamp.get("date_line") or "", stamp.get("time_line") or ""]
            pdf.set_xy(x + 2, cy + seal_r + 0.4)
            pdf.multi_cell(w - 4, 2.6, _pdf_text("\n".join(lines)), align="C")
    put(x + 1.5, y + h - 4.5, w - 3, 3.5, "Authorised Signatory", size=6.5, align="R")


def render_invoice_pdf(data: dict[str, Any], *, digital_sign: bool = True) -> bytes:
    """Tally-style GST tax invoice. Selectable Helvetica text. No IRN/e-invoice QR."""
    from fpdf import FPDF

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=False, margin=8)
    pdf.add_page()
    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.2)

    x0, y0 = 8.0, 8.0
    w = 194.0
    x1 = x0 + w
    mid = x0 + 108.0

    def put(x: float, y: float, cw: float, ch: float, text: str, *, bold: bool = False, size: int = 7, align: str = "L") -> None:
        pdf.set_xy(x, y)
        pdf.set_font("Helvetica", "B" if bold else "", size)
        pdf.cell(cw, ch, _pdf_text(text), align=align)

    def wrap(x: float, y: float, cw: float, text: str, *, bold: bool = False, size: int = 7, lh: float = 3.4) -> float:
        pdf.set_xy(x, y)
        pdf.set_font("Helvetica", "B" if bold else "", size)
        pdf.multi_cell(cw, lh, _pdf_text(text))
        return float(pdf.get_y())

    seller = data.get("seller") if isinstance(data.get("seller"), dict) else {}
    mode = data.get("tax_mode")
    hsn = saas_invoice_hsn(data.get("hsn_sac"))
    qty = str(data.get("quantity") or 1)
    uom = str(data.get("uom") or "Nos")
    inv_no = str(data.get("invoice_number") or "")
    inv_dt = _display_date(data.get("invoice_date"))
    pay_ref = str(data.get("payment_code") or data.get("payment_reference") or "")
    pay_method = str(data.get("payment_method") or "")
    vendor = str(data.get("vendor_code") or "")
    start = _display_date(data.get("subscription_start_date"))
    end = _display_date(data.get("subscription_end_date"))
    period = str(data.get("billing_period_label") or data.get("billing_period") or "")
    terms = f"{period}  {start} to {end}".strip()

    # Outer title
    pdf.rect(x0, y0, w, 8)
    put(x0, y0 + 1.5, w, 5, "TAX INVOICE", bold=True, size=12, align="C")

    header_y = y0 + 8
    header_h = 42
    pdf.rect(x0, header_y, mid - x0, header_h)
    pdf.rect(mid, header_y, x1 - mid, header_h)

    sy = header_y + 1.5
    for i, line in enumerate(_party_lines(data, seller=True)):
        sy = wrap(x0 + 1.5, sy, mid - x0 - 3, line, bold=i == 0, size=9 if i == 0 else 7, lh=3.6)
        if sy > header_y + header_h - 2:
            break

    meta_rows = [
        ("Invoice No.", inv_no, "Dated", inv_dt),
        ("Delivery Note", "", "Mode/Terms of Payment", pay_method),
        ("Reference No. & Date.", pay_ref, "Other References", ""),
        ("Buyer's Order No.", "", "Dated", ""),
        ("Dispatch Doc No.", "", "Delivery Note Date", ""),
        ("Dispatched through", "", "Destination", ""),
        ("Supplier / Vendor Code", vendor, "Terms of Delivery", terms),
    ]
    rh = header_h / len(meta_rows)
    mw = x1 - mid
    col = mw / 2
    for i, (l1, v1, l2, v2) in enumerate(meta_rows):
        y = header_y + i * rh
        pdf.line(mid, y, x1, y)
        pdf.line(mid + col, y, mid + col, y + rh)
        put(mid + 0.6, y + 0.2, col - 1.2, 3, l1, size=5.5)
        put(mid + 0.6, y + 2.6, col - 1.2, 3, v1, bold=True, size=6.5)
        put(mid + col + 0.6, y + 0.2, col - 1.2, 3, l2, size=5.5)
        put(mid + col + 0.6, y + 2.6, col - 1.2, 3, v2, bold=True, size=6.5)
    pdf.line(mid, header_y + header_h, x1, header_y + header_h)

    party_y = header_y + header_h
    party_h = 32
    split = x0 + w / 2
    pdf.rect(x0, party_y, split - x0, party_h)
    pdf.rect(split, party_y, x1 - split, party_h)
    put(x0 + 1.5, party_y + 0.5, split - x0 - 3, 4, "Consignee (Ship to)", bold=True, size=7)
    put(split + 1.5, party_y + 0.5, x1 - split - 3, 4, "Buyer (Bill to)", bold=True, size=7)
    by = party_y + 5
    wrap_y = by
    for i, line in enumerate(_party_lines(data, seller=False)):
        wrap_y = wrap(x0 + 1.5, wrap_y, split - x0 - 3, line, bold=i == 0, size=8 if i == 0 else 7, lh=3.4)
    wrap_y = by
    for i, line in enumerate(_party_lines(data, seller=False)):
        wrap_y = wrap(split + 1.5, wrap_y, x1 - split - 3, line, bold=i == 0, size=8 if i == 0 else 7, lh=3.4)

    # Line items
    cols = [8, 78, 22, 16, 22, 14, 34]
    headers = ["SI", "Description of Services", "HSN/SAC", "Quantity", "Rate", "per", "Amount"]
    ty = party_y + party_h
    th = 7
    pdf.rect(x0, ty, w, th)
    cx = x0
    for i, (cw, label) in enumerate(zip(cols, headers, strict=True)):
        if i:
            pdf.line(cx, ty, cx, ty + th)
        put(cx, ty + 1.5, cw, 4, label, bold=True, size=6.5, align="C")
        cx += cw

    row_h = 10
    iy = ty + th
    pdf.rect(x0, iy, w, row_h)
    desc = str(data.get("line_description") or "")
    vals = [
        "1",
        desc,
        hsn,
        f"{qty} {uom}",
        _indian_comma(data.get("rate")),
        uom,
        _indian_comma(data.get("taxable_amount")),
    ]
    aligns = ["C", "L", "C", "C", "R", "C", "R"]
    cx = x0
    for i, (cw, val, al) in enumerate(zip(cols, vals, aligns, strict=True)):
        if i:
            pdf.line(cx, iy, cx, iy + row_h)
        pad = 0.8 if al != "C" else 0
        put(cx + pad, iy + 2.5, cw - pad * 2, 5, val, size=7, align=al)
        cx += cw

    tax_rows: list[tuple[str, str]] = []
    if mode == TAX_CGST_SGST:
        tax_rows.append((f"CGST @ {data.get('cgst_rate')}%", _indian_comma(data.get("cgst"))))
        tax_rows.append((f"SGST @ {data.get('sgst_rate')}%", _indian_comma(data.get("sgst"))))
    else:
        tax_rows.append((f"IGST @ {data.get('igst_rate')}%", _indian_comma(data.get("igst"))))

    gy = iy + row_h
    for label, amt in tax_rows:
        pdf.rect(x0, gy, w, 6)
        cx = x0
        for i, cw in enumerate(cols):
            if i:
                pdf.line(cx, gy, cx, gy + 6)
            if i == 1:
                put(cx + 8, gy + 1, cw - 10, 4, label, size=7, align="R")
            if i == 6:
                put(cx, gy + 1, cw - 1, 4, amt, size=7, align="R")
            cx += cw
        gy += 6

    pdf.rect(x0, gy, w, 7)
    cx = x0
    for i, cw in enumerate(cols):
        if i:
            pdf.line(cx, gy, cx, gy + 7)
        if i == 1:
            put(cx + 1, gy + 1.5, cw - 2, 4, "Total", bold=True, size=8)
        if i == 3:
            put(cx, gy + 1.5, cw, 4, f"{qty} {uom}", bold=True, size=7, align="C")
        if i == 6:
            put(cx, gy + 1.5, cw - 1, 4, _indian_comma(data.get("grand_total")), bold=True, size=8, align="R")
        cx += cw

    words_y = gy + 7
    pdf.rect(x0, words_y, w, 10)
    put(x0 + 1.5, words_y + 0.5, w - 40, 4, "Amount Chargeable (in words)", size=6)
    put(x0 + w - 22, words_y + 0.5, 20, 4, "E. & O.E", size=6, align="R")
    put(x0 + 1.5, words_y + 4.5, w - 4, 5, _amount_in_words(data.get("grand_total")), bold=True, size=8)

    # HSN tax summary
    hy = words_y + 10
    if mode == TAX_CGST_SGST:
        tax_headers = ["HSN/SAC", "Taxable Value", "CGST Rate", "CGST Amount", "SGST Rate", "SGST Amount", "Total Tax Amount"]
        tax_vals = [
            hsn,
            _indian_comma(data.get("taxable_amount")),
            f"{data.get('cgst_rate')}%",
            _indian_comma(data.get("cgst")),
            f"{data.get('sgst_rate')}%",
            _indian_comma(data.get("sgst")),
            _indian_comma(data.get("total_tax")),
        ]
        tcols = [28, 30, 22, 28, 22, 28, 36]
    else:
        tax_headers = ["HSN/SAC", "Taxable Value", "IGST Rate", "IGST Amount", "Total Tax Amount"]
        tax_vals = [
            hsn,
            _indian_comma(data.get("taxable_amount")),
            f"{data.get('igst_rate')}%",
            _indian_comma(data.get("igst")),
            _indian_comma(data.get("total_tax")),
        ]
        tcols = [36, 40, 28, 40, 50]
    pdf.rect(x0, hy, w, 6)
    cx = x0
    for i, (cw, label) in enumerate(zip(tcols, tax_headers, strict=True)):
        if i:
            pdf.line(cx, hy, cx, hy + 6)
        put(cx, hy + 1.2, cw, 4, label, bold=True, size=6, align="C")
        cx += cw
    hy2 = hy + 6
    pdf.rect(x0, hy2, w, 6)
    cx = x0
    for i, (cw, val) in enumerate(zip(tcols, tax_vals, strict=True)):
        if i:
            pdf.line(cx, hy2, cx, hy2 + 6)
        put(cx, hy2 + 1.2, cw, 4, val, size=7, align="C")
        cx += cw
    hy3 = hy2 + 6
    pdf.rect(x0, hy3, w, 6)
    put(x0 + 1, hy3 + 1.2, 40, 4, "Total", bold=True, size=7)
    put(x1 - 38, hy3 + 1.2, 36, 4, _indian_comma(data.get("total_tax")), bold=True, size=7, align="C")

    tw = hy3 + 6
    pan = (seller or {}).get("pan") if isinstance(seller, dict) else None
    tax_h = 14 if pan else 8
    pdf.rect(x0, tw, w, tax_h)
    put(x0 + 1.5, tw + 0.4, w - 3, 3.5, "Tax Amount (in words) :", size=6)
    put(x0 + 1.5, tw + 3.6, w - 3, 4, _amount_in_words(data.get("total_tax")), bold=True, size=7)
    if pan:
        put(x0 + 1.5, tw + 8.2, w - 3, 4, f"Company's PAN : {pan}", size=7)

    bank_y = tw + tax_h
    bank_lines = seller_invoice_bank_lines(seller if isinstance(seller, dict) else None)
    bank_h = 5 + len(bank_lines) * 3.4
    pdf.rect(x0, bank_y, w, bank_h)
    put(x0 + 1.5, bank_y + 0.4, w - 3, 4, "Company's Bank Details", bold=True, size=7)
    for i, (label, value) in enumerate(bank_lines):
        put(x0 + 1.5, bank_y + 4.2 + i * 3.4, w - 3, 3.4, f"{label}: {value}", size=6.5)

    foot = bank_y + bank_h
    split_f = x0 + 100
    fh = 44
    pdf.rect(x0, foot, split_f - x0, fh)
    pdf.rect(split_f, foot, x1 - split_f, fh)
    put(x0 + 1.5, foot + 1, 90, 4, "Declaration", bold=True, size=7)
    wrap(
        x0 + 1.5,
        foot + 5.5,
        split_f - x0 - 3,
        "We declare that this invoice shows the actual price of the "
        "services described and that all particulars are true and correct.",
        size=6.5,
        lh=3.3,
    )
    put(x0 + 1.5, foot + fh - 8, 90, 4, "Customer's Seal and Signature", size=6.5)
    seller_name = (seller or {}).get("business_name") or "TheAIQualisys"
    sign_name = ((seller or {}).get("authorised_signatory_name") or "").strip() if isinstance(seller, dict) else ""
    stamp = data.get("digital_signatory") if isinstance(data.get("digital_signatory"), dict) else None
    if not stamp:
        stamp = adobe_digital_sign_stamp(sign_name, data.get("digitally_signed_at") or data.get("payment_verified_at"))
    _draw_digital_signatory(
        pdf,
        put,
        x=split_f,
        y=foot,
        w=x1 - split_f,
        h=fh,
        seller_name=seller_name,
        stamp=stamp,
        include_stamp=digital_sign,
    )

    notes = data.get("terms_notes") or ((seller or {}).get("terms_notes") if isinstance(seller, dict) else None)
    if notes:
        wrap(x0, foot + fh + 1, w, str(notes), size=6, lh=3)

    city = (seller or {}).get("city") or (seller or {}).get("state") or ""
    if city:
        put(x0, 285, w, 4, f"SUBJECT TO {str(city).upper()} JURISDICTION", bold=True, size=7, align="C")
    return bytes(pdf.output())
