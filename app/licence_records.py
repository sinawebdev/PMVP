"""Customer licences: who holds one, how long it runs, and where it stands today.

A licence belongs to one customer: a payroll bureau, or a company Payrolla runs
directly. A bureau's licence covers every company it runs, so those companies
have none of their own. Renewing adds a row; the old one stays as the record of
what was agreed.

Where a licence stands (``standing``) is worked out from its dates on each
request. Nothing stores it, so no scheduled job can leave a customer in the
wrong state. Nothing is blocked by it yet either: today it drives the licence
screens and one notice for the customer's own administrator.

This is separate from ``DesktopLicence``, the signed files the desktop app
checks offline (app.desktop_licences).
"""

from collections import namedtuple
from datetime import date, timedelta

from flask import current_app
from sqlalchemy import func

from app import db
from app.models import Bureau, ClientCompany, Employee, utc_now

ENDING_SOON_DAYS = 30
GRACE_DAYS = 14

KIND_TRIAL, KIND_PAID, KIND_COMPLIMENTARY = "trial", "paid", "complimentary"
KINDS = {KIND_PAID: "Paid", KIND_TRIAL: "Free trial", KIND_COMPLIMENTARY: "Complimentary"}
PAYMENT_METHODS = {"momo": "Mobile money", "bank": "Bank transfer", "cash": "Cash", "cheque": "Cheque"}

NONE, UPCOMING, TRIAL, ACTIVE = "none", "upcoming", "trial", "active"
ENDING, GRACE, ENDED, SUSPENDED = "ending", "grace", "ended", "suspended"
# state -> (label, Bootstrap badge tone, portal badge tone). Most urgent first:
# the licence list sorts by this order.
STATES = {
    SUSPENDED: ("Suspended", "danger", "warn"),
    ENDED: ("Ended", "danger", "warn"),
    GRACE: ("Grace period", "warning", "warn"),
    NONE: ("No licence", "warning", "warn"),
    ENDING: ("Ending soon", "warning", "warn"),
    UPCOMING: ("Not started", "info", ""),
    TRIAL: ("Free trial", "info", ""),
    ACTIVE: ("Active", "success", "ok"),
}


class Licence(db.Model):
    __tablename__ = "licence"
    __table_args__ = (
        db.CheckConstraint(
            "(client_company_id IS NULL) <> (bureau_id IS NULL)", name="ck_licence_one_holder"
        ),
        db.CheckConstraint("ends_on > starts_on", name="ck_licence_dates"),
    )

    id = db.Column(db.Integer, primary_key=True)
    client_company_id = db.Column(
        db.Integer, db.ForeignKey("client_company.id", name="fk_licence_company"), index=True)
    bureau_id = db.Column(db.Integer, db.ForeignKey("bureau.id", name="fk_licence_bureau"), index=True)
    plan = db.Column(db.String(20), nullable=False)
    kind = db.Column(db.String(20), nullable=False)
    employee_limit = db.Column(db.Integer, nullable=False)
    starts_on = db.Column(db.Date, nullable=False)
    # The last day it covers, not the day after.
    ends_on = db.Column(db.Date, nullable=False)
    # The price agreed for this licence's whole term. NULL when none was.
    amount = db.Column(db.Float)
    notes = db.Column(db.Text)
    suspended_at = db.Column(db.DateTime)
    suspended_reason = db.Column(db.String(255))
    created_by_id = db.Column(db.Integer, db.ForeignKey("user.id", name="fk_licence_created_by"))
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)

    client_company = db.relationship("ClientCompany")
    bureau = db.relationship("Bureau")
    created_by = db.relationship("User")
    payments = db.relationship("LicencePayment", back_populates="licence",
                               order_by="LicencePayment.received_on.desc(), LicencePayment.id.desc()")

    @property
    def holder(self):
        return self.bureau if self.bureau_id is not None else self.client_company

    @property
    def paid(self):
        return round(sum(p.amount for p in self.payments), 2)

    @property
    def balance(self):
        """What is still owed, or None when no price was agreed."""
        return None if self.amount is None else round(self.amount - self.paid, 2)


class LicencePayment(db.Model):
    __tablename__ = "licence_payment"

    id = db.Column(db.Integer, primary_key=True)
    licence_id = db.Column(
        db.Integer, db.ForeignKey("licence.id", name="fk_licence_payment_licence"),
        nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False)
    method = db.Column(db.String(20), nullable=False)
    reference = db.Column(db.String(80))
    received_on = db.Column(db.Date, nullable=False)
    recorded_by_id = db.Column(
        db.Integer, db.ForeignKey("user.id", name="fk_licence_payment_recorded_by"))
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)

    licence = db.relationship("Licence", back_populates="payments")
    recorded_by = db.relationship("User")


# --- where a customer stands --------------------------------------------------

class Standing(namedtuple("Standing", "state licence ends_on days_left")):
    """``ends_on`` is the last covered day, counting any renewal that follows on."""

    __slots__ = ()

    @property
    def label(self):
        return STATES[self.state][0]

    @property
    def tone(self):
        return STATES[self.state][1]

    @property
    def portal_tone(self):
        return STATES[self.state][2]

    @property
    def grace_ends_on(self):
        return self.ends_on + timedelta(days=GRACE_DAYS)


def standing(licences, day):
    """Where the holder of ``licences`` stands on ``day``.

    The licence in force is the one that started most recently. A renewal that
    begins the day after it ends (or earlier) carries the end date forward, so
    someone who has already renewed is not told their licence is ending.
    """
    licences = sorted(licences, key=lambda row: (row.starts_on, row.id or 0))
    started = [row for row in licences if row.starts_on <= day]
    if not started:
        if licences:
            return Standing(UPCOMING, licences[0], licences[0].ends_on, None)
        return Standing(NONE, None, None, None)

    current = started[-1]
    ends_on = current.ends_on
    for row in licences[len(started):]:
        if row.starts_on <= ends_on + timedelta(days=1):
            ends_on = max(ends_on, row.ends_on)
    days_left = (ends_on - day).days

    if current.suspended_at is not None:
        state = SUSPENDED
    elif days_left < -GRACE_DAYS:
        state = ENDED
    elif days_left < 0:
        state = GRACE
    elif days_left <= ENDING_SOON_DAYS:
        state = ENDING
    else:
        state = TRIAL if current.kind == KIND_TRIAL else ACTIVE
    return Standing(state, current, ends_on, days_left)


# --- customers ------------------------------------------------------------------

class Customer:
    """One licence holder: a bureau, or a company no bureau runs."""

    def __init__(self, org):
        self.org = org
        self.is_bureau = isinstance(org, Bureau)

    @property
    def name(self):
        return self.org.name

    @property
    def email(self):
        return self.org.contact_email if self.is_bureau else self.org.email

    @property
    def key(self):
        """The form's name for this customer, e.g. ``bureau-3``."""
        return f"{'bureau' if self.is_bureau else 'company'}-{self.org.id}"

    @property
    def columns(self):
        return {"bureau_id": self.org.id} if self.is_bureau else {"client_company_id": self.org.id}

    def licences(self):
        return Licence.query.filter_by(**self.columns).order_by(
            Licence.starts_on.desc(), Licence.id.desc()).all()

    def standing(self, day=None):
        return standing(self.licences(), day or date.today())

    def active_employees(self):
        query = db.session.query(func.count(Employee.id)).filter(Employee.status == "Active")
        if self.is_bureau:
            query = query.join(ClientCompany, Employee.client_company_id == ClientCompany.id).filter(
                ClientCompany.bureau_id == self.org.id)
        else:
            query = query.filter(Employee.client_company_id == self.org.id)
        return query.scalar() or 0


def customer_of(licence):
    return Customer(licence.holder)


def customer_from_key(key):
    """The customer a form named, or None. The demo workspace never holds one."""
    kind, _, ident = (key or "").partition("-")
    model = {"bureau": Bureau, "company": ClientCompany}.get(kind)
    if model is None or not ident.isdigit():
        return None
    org = db.session.get(model, int(ident))
    if org is None or org.is_demo or (kind == "company" and org.bureau_id is not None):
        return None
    return Customer(org)


def customer_for_user(user):
    """The customer whose licence covers this login, or None for Payrolla staff."""
    if getattr(user, "bureau", None) is not None:
        org = user.bureau
    elif getattr(user, "client_company_id", None) is not None:
        company = db.session.get(ClientCompany, user.client_company_id)
        org = company.bureau if company is not None and company.bureau_id is not None else company
    else:
        return None
    return None if org is None or org.is_demo else Customer(org)


class Row(namedtuple("Row", "customer standing employees")):
    __slots__ = ()

    @property
    def over_limit(self):
        licence = self.standing.licence
        return licence is not None and self.employees > licence.employee_limit


def all_customers(day=None):
    """Every customer with its standing and headcount, the most urgent first.

    Four queries however many customers there are."""
    day = day or date.today()
    customers = [Customer(b) for b in Bureau.query.filter(Bureau.is_demo.is_(False))]
    customers += [Customer(c) for c in ClientCompany.query.filter(
        ClientCompany.is_demo.is_(False), ClientCompany.bureau_id.is_(None))]
    held = {}
    for row in Licence.query:
        held.setdefault(("bureau", row.bureau_id) if row.bureau_id else ("company", row.client_company_id),
                        []).append(row)
    heads = {}
    for company_id, bureau_id, count in (
        db.session.query(ClientCompany.id, ClientCompany.bureau_id, func.count(Employee.id))
        .join(Employee, Employee.client_company_id == ClientCompany.id)
        .filter(Employee.status == "Active")
        .group_by(ClientCompany.id, ClientCompany.bureau_id)
    ):
        key = ("bureau", bureau_id) if bureau_id else ("company", company_id)
        heads[key] = heads.get(key, 0) + count

    rows = []
    for customer in customers:
        key = ("bureau" if customer.is_bureau else "company", customer.org.id)
        rows.append(Row(customer, standing(held.get(key, []), day), heads.get(key, 0)))
    order = list(STATES)
    return sorted(rows, key=lambda row: (order.index(row.standing.state), row.customer.name.lower()))


# --- starting and moving licences -------------------------------------------------

def start_trial(org, plan, user_id=None):
    """Give a new customer the free trial on offer. Returns the row, or None when
    the offer has ended or they already hold a licence. Caller commits."""
    from app.desktop_licences import trial_offer_ends

    if current_app.config["IS_DESKTOP"] or org.is_demo:
        return None
    customer = Customer(org)
    ends, today = trial_offer_ends(), date.today()
    if ends is None or ends <= today or customer.licences():
        return None
    licence = Licence(plan=plan, kind=KIND_TRIAL, starts_on=today, ends_on=ends,
                      employee_limit=current_app.config["TRIAL_MAX_EMPLOYEES"],
                      created_by_id=user_id, **customer.columns)
    db.session.add(licence)
    return licence


def move_to_bureau(company, bureau):
    """A company that becomes a bureau keeps what it agreed. Caller commits."""
    Licence.query.filter_by(client_company_id=company.id).update(
        {"client_company_id": None, "bureau_id": bureau.id}, synchronize_session="fetch")


def notice_for(user, day=None):
    """What a customer's administrator should be told about their licence, or None.

    Only the people who can act on it see it: a preparer or officer cannot renew.
    """
    from app.roles import BUREAU_ADMIN, CLIENT_ADMIN, normalise_role

    if normalise_role(getattr(user, "role", None)) not in (BUREAU_ADMIN, CLIENT_ADMIN):
        return None
    if getattr(user, "client_company_id", None) is not None:
        company = db.session.get(ClientCompany, user.client_company_id)
        if company is None or company.bureau_id is not None:
            return None  # the bureau's licence, and the bureau's to renew
    customer = customer_for_user(user)
    if customer is None:
        return None
    now = customer.standing(day)
    if now.state not in (ENDING, GRACE, ENDED, SUSPENDED):
        return None
    what = "free trial" if now.licence.kind == KIND_TRIAL else "Payrolla licence"
    when = f"{now.ends_on.day} {now.ends_on:%B %Y}"
    text = {
        ENDING: f"Your {what} ends on {when}.",
        GRACE: f"Your {what} ended on {when}.",
        ENDED: f"Your {what} ended on {when}.",
        SUSPENDED: "Your Payrolla licence is suspended.",
    }[now.state]
    return {"state": now.state, "text": text, "urgent": now.state != ENDING}
