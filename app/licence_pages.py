"""Licence screens: Payrolla's own, and the "Your plan" page a customer sees.

Payrolla staff list every customer, open one, give or renew a licence, record
what was paid, and suspend. A company or bureau administrator sees their own
plan and nothing they can change; renewing is a conversation with Payrolla.

Not registered on a desktop install (app/__init__.py): there the licence is the
signed file it was activated with, and these records would contradict it.
"""

from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user

from app import db
from app.audit import record_audit
from app.auth import role_required
from app.bureau_scope import payrolla_staff_required
from app.licence_records import (
    GRACE_DAYS,
    KIND_PAID,
    KINDS,
    PAYMENT_METHODS,
    SUSPENDED,
    Customer,
    Licence,
    LicencePayment,
    all_customers,
    customer_from_key,
    customer_of,
)
from app.paging import paginate_list
from app.permissions import CLIENT_MANAGEMENT_ROLES, COMPANY_TEAM_ROLES, TEAM_ROLES
from app.plans import PLANS, feature_labels, plan_name
from app.team import bureau_team_required
from app.tenancy import active_tenant_id, tenant_role_required

plans_bp = Blueprint("plans", __name__)

MAX_EMPLOYEES = 100_000
MAX_AMOUNT = 100_000_000


def _date(value):
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def _money(value):
    """A positive amount to the pesewa, or None. "nan" and "inf" parse as floats."""
    try:
        amount = round(float((value or "").replace(",", "").strip()), 2)
    except ValueError:
        return None
    return amount if 0 < amount <= MAX_AMOUNT else None


def _long(day):
    return f"{day.day} {day:%B %Y}"


def _customer_or_404(key):
    customer = customer_from_key(key)
    if customer is None:
        abort(404)
    return customer


def _licence_or_404(licence_id):
    licence = db.get_or_404(Licence, licence_id)
    if licence.holder is None or licence.holder.is_demo:
        abort(404)
    return licence


def _back_to(customer):
    return redirect(url_for("plans.customer", key=customer.key))


# --- Payrolla staff ---------------------------------------------------------------


@plans_bp.route("/licences")
@role_required(*CLIENT_MANAGEMENT_ROLES)
@payrolla_staff_required
def licences():
    rows = all_customers()
    return render_template("licences.html", page=paginate_list(rows), plan_name=plan_name)


@plans_bp.route("/licences/<key>")
@role_required(*CLIENT_MANAGEMENT_ROLES)
@payrolla_staff_required
def customer(key):
    return _render_customer(_customer_or_404(key))


def _render_customer(who, errors=None, form=None, status=200):
    return render_template(
        "licence_customer.html", customer=who, now=who.standing(), employees=who.active_employees(),
        page=paginate_list(who.licences()), plan_name=plan_name, kinds=KINDS,
        methods=PAYMENT_METHODS, grace_days=GRACE_DAYS, suspended=SUSPENDED,
        payment_errors=errors or {},
        payment_form=form or {"received_on": date.today().isoformat(), "method": "momo"},
    ), status


def validate_licence(form):
    """``(values, errors)`` for the licence form. Values keep what was typed so a
    refused form can be shown again; the parsed ones are under ``clean``."""
    values = {name: (form.get(name) or "").strip()
              for name in ("plan", "kind", "employee_limit", "starts_on", "ends_on", "amount", "notes")}
    errors, clean = {}, {"notes": values["notes"] or None, "amount": None}
    if values["plan"] in PLANS:
        clean["plan"] = values["plan"]
    else:
        errors["plan"] = "Choose a plan."
    if values["kind"] in KINDS:
        clean["kind"] = values["kind"]
    else:
        errors["kind"] = "Choose paid, free trial or complimentary."
    limit = values["employee_limit"].replace(",", "")
    if limit.isascii() and limit.isdigit() and 1 <= int(limit) <= MAX_EMPLOYEES:
        clean["employee_limit"] = int(limit)
    else:
        errors["employee_limit"] = f"Enter a whole number from 1 to {MAX_EMPLOYEES:,}."
    clean["starts_on"], clean["ends_on"] = _date(values["starts_on"]), _date(values["ends_on"])
    if clean["starts_on"] is None:
        errors["starts_on"] = "Enter the first day it covers."
    if clean["ends_on"] is None:
        errors["ends_on"] = "Enter the last day it covers."
    elif clean["starts_on"] is not None and clean["ends_on"] <= clean["starts_on"]:
        errors["ends_on"] = "The last day must be after the first."
    if values["amount"]:
        clean["amount"] = _money(values["amount"])
        if clean["amount"] is None:
            errors["amount"] = "Enter an amount in cedis, for example 1200.00, or leave it blank."
    if len(values["notes"]) > 2000:
        errors["notes"] = "Keep notes under 2,000 characters."
    return values, clean, errors


def _year_from(start):
    """The last day of a year that begins on ``start``."""
    try:
        return start.replace(year=start.year + 1) - timedelta(days=1)
    except ValueError:  # 29 February
        return start + timedelta(days=364)


def _suggested(who):
    """What a new licence starts filled in with: the same terms, following on."""
    now, today = who.standing(), date.today()
    old = who.licences()[0] if now.licence is not None else None
    start = today
    if now.ends_on is not None and now.ends_on >= today:
        start = now.ends_on + timedelta(days=1)
    plan = PLANS[old.plan] if old is not None and old.plan in PLANS else PLANS["professional"]
    return {
        "plan": plan.key, "kind": KIND_PAID,
        "employee_limit": old.employee_limit if old is not None else plan.employee_limit,
        "starts_on": start.isoformat(), "ends_on": _year_from(start).isoformat(),
        "amount": f"{old.amount:.2f}" if old is not None and old.amount else "", "notes": "",
    }


def _render_form(who, values, errors=None, licence=None, status=200):
    return render_template("licence_form.html", customer=who, licence=licence, values=values,
                           errors=errors or {}, plans=PLANS.values(), kinds=KINDS,
                           feature_labels=feature_labels), status


def _terms(licence):
    price = f"GHS {licence.amount:,.2f}" if licence.amount is not None else "no price"
    return (f"{plan_name(licence.plan)}, {KINDS[licence.kind].lower()}, up to "
            f"{licence.employee_limit:,} employees, {licence.starts_on} to {licence.ends_on}, {price}")


@plans_bp.route("/licences/<key>/new", methods=["GET", "POST"])
@role_required(*CLIENT_MANAGEMENT_ROLES)
@payrolla_staff_required
def new(key):
    who = _customer_or_404(key)
    if request.method == "GET":
        return _render_form(who, _suggested(who))
    values, clean, errors = validate_licence(request.form)
    if errors:
        return _render_form(who, values, errors)
    licence = Licence(created_by_id=current_user.id, **clean, **who.columns)
    db.session.add(licence)
    db.session.flush()
    record_audit("Licence added", licence, f"{who.name}: {_terms(licence)}.")
    db.session.commit()
    flash(f"{who.name} is licensed to {_long(licence.ends_on)}.", "success")
    return _back_to(who)


@plans_bp.route("/licences/<int:licence_id>/edit", methods=["GET", "POST"])
@role_required(*CLIENT_MANAGEMENT_ROLES)
@payrolla_staff_required
def edit(licence_id):
    """Correct a licence. Renewing is a new one, so the old terms stay on record."""
    licence = _licence_or_404(licence_id)
    who = customer_of(licence)
    if request.method == "GET":
        return _render_form(who, {
            "plan": licence.plan, "kind": licence.kind, "employee_limit": licence.employee_limit,
            "starts_on": licence.starts_on.isoformat(), "ends_on": licence.ends_on.isoformat(),
            "amount": "" if licence.amount is None else f"{licence.amount:.2f}",
            "notes": licence.notes or "",
        }, licence=licence)
    values, clean, errors = validate_licence(request.form)
    if errors:
        return _render_form(who, values, errors, licence=licence)
    before = _terms(licence)
    for name, value in clean.items():
        setattr(licence, name, value)
    record_audit("Licence changed", licence, f"{who.name}: was {before}. Now {_terms(licence)}.")
    db.session.commit()
    flash("Licence updated.", "success")
    return _back_to(who)


@plans_bp.route("/licences/<int:licence_id>/payments", methods=["POST"])
@role_required(*CLIENT_MANAGEMENT_ROLES)
@payrolla_staff_required
def add_payment(licence_id):
    licence = _licence_or_404(licence_id)
    who = customer_of(licence)
    form = {name: (request.form.get(name) or "").strip()
            for name in ("amount", "method", "reference", "received_on")}
    amount, received = _money(form["amount"]), _date(form["received_on"])
    errors = {}
    if amount is None:
        errors["amount"] = "Enter the amount received in cedis, for example 1200.00."
    if form["method"] not in PAYMENT_METHODS:
        errors["method"] = "Choose how it was paid."
    if received is None or received > date.today():
        errors["received_on"] = "Enter the day it was received, today or earlier."
    if len(form["reference"]) > 80:
        errors["reference"] = "Keep the reference under 80 characters."
    if errors:
        return _render_customer(who, errors, form)
    payment = LicencePayment(licence=licence, amount=amount, method=form["method"],
                             reference=form["reference"] or None, received_on=received,
                             recorded_by_id=current_user.id)
    db.session.add(payment)
    db.session.flush()
    record_audit("Licence payment recorded", licence,
                 f"{who.name}: GHS {amount:,.2f} by {PAYMENT_METHODS[payment.method].lower()} on "
                 f"{received}, reference {payment.reference or 'none'}.")
    db.session.commit()
    flash(f"Payment of GHS {amount:,.2f} recorded.", "success")
    return _back_to(who)


@plans_bp.route("/licences/payments/<int:payment_id>/remove", methods=["POST"])
@role_required(*CLIENT_MANAGEMENT_ROLES)
@payrolla_staff_required
def remove_payment(payment_id):
    """Take back a payment entered by mistake. The audit trail keeps both steps."""
    payment = db.get_or_404(LicencePayment, payment_id)
    licence = _licence_or_404(payment.licence_id)
    who = customer_of(licence)
    record_audit("Licence payment removed", licence,
                 f"{who.name}: GHS {payment.amount:,.2f} received {payment.received_on}, "
                 f"reference {payment.reference or 'none'}.")
    db.session.delete(payment)
    db.session.commit()
    flash("Payment removed.", "success")
    return _back_to(who)


@plans_bp.route("/licences/<int:licence_id>/suspend", methods=["POST"])
@role_required(*CLIENT_MANAGEMENT_ROLES)
@payrolla_staff_required
def suspend(licence_id):
    licence = _licence_or_404(licence_id)
    who = customer_of(licence)
    if licence.suspended_at is None:
        licence.suspended_at = datetime.now(timezone.utc)
        licence.suspended_reason = (request.form.get("reason") or "").strip()[:255] or None
        record_audit("Licence suspended", licence,
                     f"{who.name}. Reason: {licence.suspended_reason or 'none given'}.")
        db.session.commit()
        flash(f"{who.name}'s licence is suspended. They can still sign in and work for now; "
              "their administrator sees a notice.", "warning")
    return _back_to(who)


@plans_bp.route("/licences/<int:licence_id>/resume", methods=["POST"])
@role_required(*CLIENT_MANAGEMENT_ROLES)
@payrolla_staff_required
def resume(licence_id):
    licence = _licence_or_404(licence_id)
    who = customer_of(licence)
    if licence.suspended_at is not None:
        licence.suspended_at = licence.suspended_reason = None
        record_audit("Licence resumed", licence, f"{who.name}.")
        db.session.commit()
        flash(f"{who.name}'s licence is active again.", "success")
    return _back_to(who)


# --- the customer's own page --------------------------------------------------------
# The people who manage a customer's logins (TEAM_ROLES, COMPANY_TEAM_ROLES) are its
# administrators, and the ones who would renew.


def _plan_context(who):
    now = who.standing()
    return {
        "now": now, "employees": who.active_employees(), "grace_days": GRACE_DAYS,
        "plan": plan_name(now.licence.plan) if now.licence else None,
        "features": feature_labels(now.licence.plan) if now.licence else [],
        "kind": KINDS.get(now.licence.kind) if now.licence else None,
    }


@plans_bp.route("/plan")
@role_required(*TEAM_ROLES)
@bureau_team_required
def bureau_plan():
    return render_template("plan.html", customer_name=current_user.bureau.name,
                           **_plan_context(Customer(current_user.bureau)))


@plans_bp.route("/company/plan")
@tenant_role_required(*COMPANY_TEAM_ROLES)
def company_plan():
    from app.models import ClientCompany

    company = db.session.get(ClientCompany, active_tenant_id())
    if company.bureau_id is not None:
        # Covered by its bureau's licence, whose terms are not this company's to see.
        return render_template("client/plan.html", company=company, run_by=company.bureau.name)
    return render_template("client/plan.html", company=company, run_by=None,
                           **_plan_context(Customer(company)))
