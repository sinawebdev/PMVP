from datetime import datetime, timezone

from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from app import db


def utc_now():
    return datetime.now(timezone.utc)


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(160), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(40), nullable=False, default="viewer")
    client_company_id = db.Column(db.Integer, db.ForeignKey("client_company.id"))
    # A payroll bureau's own staff (app.bureau_scope). Never set together with
    # client_company_id: a login is a company user, a bureau user, or Payrolla
    # staff (both NULL), and the check constraint keeps it that way.
    bureau_id = db.Column(
        db.Integer, db.ForeignKey("bureau.id", name="fk_user_bureau"), index=True
    )
    # Set when an invited user first chooses a password (app.invites). NULL on an
    # invited-but-not-yet-accepted login; seeded and pre-invite users are
    # treated as active because they have a usable password already.
    invited_at = db.Column(db.DateTime)
    activated_at = db.Column(db.DateTime)
    # Set when an admin removes the login from its team (app.team). The row
    # stays, because runs, expenses and the audit trail point at it; the login
    # just stops working (is_active below, and the user loader in app/__init__).
    disabled_at = db.Column(db.DateTime)

    client_company = db.relationship("ClientCompany")
    bureau = db.relationship("Bureau", foreign_keys=[bureau_id])

    __table_args__ = (
        db.CheckConstraint(
            "NOT (client_company_id IS NOT NULL AND bureau_id IS NOT NULL)",
            name="ck_user_one_scope",
        ),
    )

    @property
    def invite_pending(self):
        return self.invited_at is not None and self.activated_at is None

    @property
    def is_active(self):
        # Flask-Login's hook: login_user() refuses an inactive user.
        return self.disabled_at is None

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class Bureau(db.Model):
    """A payroll bureau: a firm that runs payroll for its own client companies.

    Its staff (``User.bureau_id``) get the operator interface limited to the
    companies whose ``bureau_id`` is this bureau, and may keep their own
    statutory-rate overrides (``StatutoryRate.bureau_id``). Companies Payrolla
    runs itself have no bureau.
    """

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False, unique=True)
    code = db.Column(db.String(20), nullable=False, unique=True)
    status = db.Column(db.String(20), nullable=False, default="Active")
    contact_email = db.Column(db.String(160))
    phone = db.Column(db.String(40))
    created_at = db.Column(db.DateTime, default=utc_now)
    # The staff-only demo workspace (app.demo_workspace): fake data whose
    # payslips are never really sent, and which Remove may delete outright.
    is_demo = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())

    companies = db.relationship("ClientCompany", back_populates="bureau")

    @property
    def is_active(self):
        return self.status == "Active"


class ClientCompany(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False, unique=True)
    # Short operator-facing handle for the tenant ("CONTOSO", "ACME"), quoted on
    # exports, support tickets, and the onboarding summary. Unique and
    # normalised to uppercase on save (see app.routes.normalise_company_code).
    # Nullable so companies onboarded before the column existed stay valid.
    company_code = db.Column(db.String(20), unique=True, index=True)
    contact_person = db.Column(db.String(120))
    phone = db.Column(db.String(40))
    email = db.Column(db.String(160))
    # Postal/office address captured at onboarding. ``location`` stays the coarse
    # city label the operator client list and sidebar have always shown; they are
    # deliberately separate fields, not a rename.
    address = db.Column(db.String(255))
    location = db.Column(db.String(120))
    service_type = db.Column(db.String(120))
    status = db.Column(db.String(20), nullable=False, default="Active")
    # Free-text onboarding context (billing quirks, contract dates, who to call).
    # Operator-plane only — never rendered in the tenant portal.
    notes = db.Column(db.Text)
    # Per-tenant branding pack for payslip emails (Phase 4, Slice 5). Each NULL
    # falls back to the global product/email config, so unset tenants are
    # unchanged.
    brand_name = db.Column(db.String(120))
    brand_color = db.Column(db.String(16))
    email_from_name = db.Column(db.String(120))
    email_reply_to = db.Column(db.String(160))
    created_at = db.Column(db.DateTime, default=utc_now)
    # The payroll bureau that runs this company's payroll. NULL means Payrolla
    # runs it (a managed company). Only that bureau's staff and Payrolla staff
    # can reach the company on the operator plane (app.bureau_scope).
    bureau_id = db.Column(
        db.Integer, db.ForeignKey("bureau.id", name="fk_client_company_bureau"), index=True
    )
    # True for the company a bureau grew out of ("set up as payroll bureau").
    # Its people sign in as the bureau's staff, so it needs no logins of its
    # own and must never be flagged as awaiting credentials.
    bureau_home = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    # A demo workspace company (app.demo_workspace). Payslips for it are never
    # handed to a real provider (app.distribution.demo). Set for every company
    # of a demo bureau by _demo_bureau_companies_are_demo below.
    is_demo = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())

    bureau = db.relationship("Bureau", back_populates="companies")
    employees = db.relationship("Employee", back_populates="client_company")
    payroll_runs = db.relationship("PayrollRun", back_populates="client_company")
    proposals = db.relationship("Proposal", back_populates="client_company")

    # --- Awaiting credentials (Phase 4, Task 4.5) ---------------------------
    # Onboarding creates the company record and nothing else; the client admin's
    # login is a separate step (an emailed invite, see app.invites). Until then a
    # company can sit fully onboarded and completely unable to sign in, so the
    # screens say so.
    #
    # DERIVED, deliberately. A stored "awaiting credentials" column would be a
    # second answer to a question the User table already answers, and it would
    # go stale the moment an identity is created or revoked.

    @property
    def awaiting_credentials(self):
        """True when nobody can sign in for this company yet.

        A bureau's home company counts its bureau's staff: they are the
        company's own people, moved to the bureau when it was set up."""
        if self.id is None:
            return True
        if self.bureau_home and self.bureau_id is not None:
            if db.session.query(
                db.session.query(User.id).filter(User.bureau_id == self.bureau_id).exists()
            ).scalar():
                return False
        return not db.session.query(
            db.session.query(User.id)
            .filter(User.client_company_id == self.id)
            .exists()
        ).scalar()

    @staticmethod
    def ids_awaiting_credentials(company_ids=None):
        """The subset of ``company_ids`` with no login identity, as a set.

        One query for a whole list page. ``awaiting_credentials`` above is the
        single-company form; calling it per row would be an N+1."""
        staff = db.aliased(User)  # the outer query already joins User
        bureau_staff = db.session.query(staff.id).filter(
            staff.bureau_id == ClientCompany.bureau_id
        ).exists()
        query = db.session.query(ClientCompany.id).outerjoin(
            User, User.client_company_id == ClientCompany.id
        ).filter(User.id.is_(None)).filter(
            db.not_(db.and_(ClientCompany.bureau_home.is_(True), bureau_staff))
        )
        if company_ids is not None:
            ids = list(company_ids)
            if not ids:
                return set()
            query = query.filter(ClientCompany.id.in_(ids))
        return {row[0] for row in query.all()}


class _ContactCompleteness:
    """Whether this worker can be reached with a payslip at all.

    Phase 6, Task 6.2. The fact was already computed in three places that did not
    agree on who got told: ``app/payroll.py::crossref_employee_records`` warned
    the *operator* at import time, ``employees/_roster_body.html`` drew a warning
    triangle on the *operator's* roster, and the tenant's own roster
    (``client/employees.html``) showed nothing whatsoever — so a company could
    see the import warning once and then have no way to find out which of its
    workers would silently never receive a payslip.

    One predicate now, rendered by one macro (``macros/ui.html::contact_badge``)
    in both portals. Kept as a mixin so the definition sits beside the columns it
    reads rather than in whichever module happened to need it first.
    """

    @property
    def has_contact(self):
        """Email, or a roster phone or MoMo number that ``normalise_gh_mobile``
        accepts. The MoMo number counts because SMS goes to it when there is no
        phone (Q4, 2026-10-01), but only a valid one: a number that cannot be
        sent to is not a contact. The import-time `no_contact` warning reads
        this property too."""
        from app.distribution.phones import normalise_gh_mobile

        return bool(
            self.email
            or normalise_gh_mobile(self.phone)
            or normalise_gh_mobile(self.momo_number)
        )


class Employee(_ContactCompleteness, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    staff_id = db.Column(db.String(60), nullable=False, index=True)
    full_name = db.Column(db.String(160), nullable=False)
    phone = db.Column(db.String(40))
    ghana_card_number = db.Column(db.String(80))
    ssnit_number = db.Column(db.String(80))
    bank_name = db.Column(db.String(120))
    bank_branch = db.Column(db.String(120))
    bank_account_number = db.Column(db.String(80))
    momo_number = db.Column(db.String(40))
    email = db.Column(db.String(160))
    # GRA Taxpayer Identification Number — captured when known, exported on the
    # GRA PAYE schedule; no dedicated capture workflow yet (hand-fill allowed).
    tin = db.Column(db.String(80))
    employment_type = db.Column(db.String(80))
    service_line = db.Column(db.String(120))
    assigned_client = db.Column(db.String(160))
    client_company_id = db.Column(db.Integer, db.ForeignKey("client_company.id"))
    status = db.Column(db.String(40), default="Active")
    # Preferred payslip delivery channel (sms/whatsapp/email). Honored by "auto" routing,
    # which still falls back to whichever contact the worker actually has.
    preferred_channel = db.Column(db.String(16))
    # Roster-maintained department (free text). Sourced from the employee record, never payroll.
    department = db.Column(db.String(80))
    # Roster-maintained job title / position, seeded from the rich workbook's
    # JOB TITLE column (reference data; never drives pay).
    job_title = db.Column(db.String(120))
    basic_salary = db.Column(db.Float, default=0)
    # Explicit hourly/salaried classification for the raw-hours engine
    # ('hourly' | 'salaried'). Seeded from the rich workbook's structure
    # (has a per-hour rate table => hourly) as a default, then editable so a
    # mis-seeded worker is corrected without a re-seed. Compute reads this to
    # decide basic derivation (hours x rate vs flat basic) — never re-inferred
    # from the presence of rate rows. Null on standard-engine employees.
    pay_type = db.Column(db.String(10))
    # Union (ICU) membership, set at raw-hours seed time from the source
    # workbook's ICU-dues column (anyone with dues > 0 is a member). Drives the
    # derived 3%-of-basic ICU deduction in the raw engine; never uploaded on a
    # thin monthly file. Salaried/standard staff stay False.
    icu_member = db.Column(db.Boolean, nullable=False, default=False)
    # GRA tax relief (marriage/dependents/disability/age) as a flat monthly
    # amount subtracted from ordinary taxable income before the PAYE bands.
    # Standing employee data, not a monthly input. The amount per relief
    # category is legally set — enter it from the current GRA circular; the
    # code deliberately hardcodes no category figures.
    tax_relief_monthly = db.Column(db.Float, default=0)
    # Eligibility is explicit: missing data never proves entitlement to the
    # junior-staff overtime concession or to provident-fund tax relief.
    overtime_is_junior = db.Column(db.Boolean, nullable=True)
    overtime_qualifying_annual_income = db.Column(db.Float, nullable=True)
    overtime_income_year = db.Column(db.Integer, nullable=True)
    pf_scheme_approved = db.Column(db.Boolean, nullable=False, default=False)
    pf_scheme_reference = db.Column(db.String(160))
    tax_relief_approval_ref = db.Column(db.String(160))
    tax_relief_category = db.Column(db.String(80))
    tax_relief_valid_from = db.Column(db.Date)
    tax_relief_valid_to = db.Column(db.Date)
    created_at = db.Column(db.DateTime, default=utc_now)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    def normalise_staff_id(self):
        """Normalise the staff_id (join key) before save: strip spaces, uppercase.

        "DCL 9" -> "DCL9", "DZ 048" -> "DZ048". Keeps payroll uploads and roster
        records resolvable to the same employee regardless of spacing/case.
        """
        import re

        if self.staff_id:
            self.staff_id = re.sub(r"\s+", "", str(self.staff_id).strip().upper())

    client_company = db.relationship("ClientCompany", back_populates="employees")
    tax_relief_approvals = db.relationship(
        "EmployeeTaxReliefApproval", back_populates="employee",
        cascade="all, delete-orphan", order_by="EmployeeTaxReliefApproval.id",
    )
    deployments = db.relationship(
        "EmployeeDeployment",
        back_populates="employee",
        cascade="all, delete-orphan",
    )


class EmployeeTaxReliefApproval(db.Model):
    """Dated GRA awards; preserve earlier approvals when roster data changes."""

    __tablename__ = "employee_tax_relief_approval"
    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(
        db.Integer, db.ForeignKey("employee.id"), nullable=False, index=True
    )
    monthly_amount = db.Column(db.Float, nullable=False)
    reference = db.Column(db.String(160), nullable=False)
    category = db.Column(db.String(80), nullable=False)
    valid_from = db.Column(db.Date, nullable=False)
    valid_to = db.Column(db.Date, nullable=False)
    recorded_at = db.Column(db.DateTime, default=utc_now)
    employee = db.relationship("Employee", back_populates="tax_relief_approvals")


class EmployeeDeployment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employee.id"), nullable=False, index=True)
    client_company_id = db.Column(db.Integer, db.ForeignKey("client_company.id"), nullable=False, index=True)
    role = db.Column(db.String(120), nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date)
    status = db.Column(db.String(40), nullable=False, default="Active")
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utc_now)

    employee = db.relationship("Employee", back_populates="deployments")
    client_company = db.relationship("ClientCompany")


class PayrollRun(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    month = db.Column(db.String(20), nullable=False)
    year = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(40), nullable=False, default="Draft")
    created_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    reviewed_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    approved_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    client_company_id = db.Column(db.Integer, db.ForeignKey("client_company.id"))
    # The StatutoryRate version this run was last calculated with (set by
    # payroll_calculations.statutory_rate_for_run while the run is still open).
    # NULL on runs calculated before November 2026. The constraint is named to
    # match migration b3d2026b1102, whose downgrade drops it by that name.
    statutory_rate_id = db.Column(
        db.Integer,
        db.ForeignKey("statutory_rates.id", name="fk_payroll_run_statutory_rate"),
    )
    statutory_rate = db.relationship("StatutoryRate")
    # Why the last tax calculation failed, in words a payroll clerk can act on.
    # NULL means it succeeded, or the run predates the column. While it is set
    # the run still shows the uploaded figures, so the risk gate holds it, and it
    # cannot be approved until someone releases that hold (app/risk.py,
    # permissions.can_approve_run).
    calculation_error = db.Column(db.String(500))
    total_workers = db.Column(db.Integer, default=0)
    total_rows_imported = db.Column(db.Integer, default=0)
    total_unique_workers = db.Column(db.Integer, default=0)
    duplicate_workers_found = db.Column(db.Integer, default=0)
    source_filename = db.Column(db.String(255))
    source_sheet_name = db.Column(db.String(160))
    detected_header_row = db.Column(db.Integer, default=0)
    import_mode = db.Column(db.String(40), default="single_client")
    import_type = db.Column(db.String(80), default="Single Company Upload")
    detected_company_name = db.Column(db.String(160))
    active_workers = db.Column(db.Integer, default=0)
    inactive_workers = db.Column(db.Integer, default=0)
    terminated_workers = db.Column(db.Integer, default=0)
    on_leave_workers = db.Column(db.Integer, default=0)
    unknown_status_workers = db.Column(db.Integer, default=0)
    total_gross_pay = db.Column(db.Float, default=0)
    total_deductions = db.Column(db.Float, default=0)
    total_net_pay = db.Column(db.Float, default=0)
    total_paye = db.Column(db.Float, default=0)
    total_ssnit = db.Column(db.Float, default=0)
    # Employer-side SSF (13%) for the whole run — an employer cost, not a
    # payslip deduction, persisted so remittances stop re-deriving it.
    total_ssnit_employer = db.Column(db.Float, default=0)
    notes = db.Column(db.Text)
    # 'standard' | 'raw'. Null means no file has been uploaded for the run yet.
    # 'raw' marks a billable raw-hours import awaiting operator pay calculation.
    upload_type = db.Column(db.String(20), nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)
    reviewed_at = db.Column(db.DateTime)
    approved_at = db.Column(db.DateTime)
    rejected_at = db.Column(db.DateTime)
    # Risk gate (Phase 5): verdict from app/risk.py at submit/oversight time.
    # risk_status is 'held' | 'accepted' | None (never scored). risk_reasons is
    # the human-readable list of tripped-rule details, ' | '-joined.
    risk_status = db.Column(db.String(16))
    risk_reasons = db.Column(db.Text)
    risk_checked_at = db.Column(db.DateTime)

    client_company = db.relationship("ClientCompany", back_populates="payroll_runs")
    creator = db.relationship("User", foreign_keys=[created_by])
    reviewer = db.relationship("User", foreign_keys=[reviewed_by])
    approver = db.relationship("User", foreign_keys=[approved_by])
    items = db.relationship(
        "PayrollItem", back_populates="payroll_run", cascade="all, delete-orphan"
    )
    voucher = db.relationship(
        "PaymentVoucher", back_populates="payroll_run", uselist=False
    )
    remittances = db.relationship("Remittance", back_populates="payroll_run")

    @property
    def warning_count(self):
        """How many imported rows carry a validation warning.

        A COUNT, not a scan. This is read from list surfaces — app/routes.py's
        client detail page sums it across *every* run of a company — and
        iterating ``self.items`` there pulled every payroll row of every run
        into memory to produce one integer.

        An unsaved run has no rows in the table yet, so it falls back to the
        pending collection; ``db.session.query`` autoflushes, so a run that has
        been added and flushed counts correctly either way.
        """
        if self.id is None:
            return sum(1 for item in self.items if item.validation_status == "Warning")
        return (
            db.session.query(db.func.count(PayrollItem.id))
            .filter(
                PayrollItem.payroll_run_id == self.id,
                PayrollItem.validation_status == "Warning",
            )
            .scalar()
            or 0
        )

    @property
    def item_count(self):
        """Imported row count, without loading the rows.

        ``total_rows_imported`` is what the importer *saw* in the workbook;
        this is what actually landed as payroll items. The detail page states
        both, and they are not always the same number."""
        if self.id is None:
            return len(self.items)
        return (
            db.session.query(db.func.count(PayrollItem.id))
            .filter(PayrollItem.payroll_run_id == self.id)
            .scalar()
            or 0
        )


class PayrollItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    # Indexed: the whole app filters items by run (payslip render, distribution,
    # exports, edit) — PayrollItem is the largest table and this FK was unindexed.
    payroll_run_id = db.Column(db.Integer, db.ForeignKey("payroll_run.id"), index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employee.id"))
    staff_id = db.Column(db.String(60))
    full_name = db.Column(db.String(160))
    status = db.Column(db.String(40))
    service_line = db.Column(db.String(120))
    job_role = db.Column(db.String(120))
    payroll_month = db.Column(db.String(40))
    ssnit_number = db.Column(db.String(80))
    ghana_card_number = db.Column(db.String(80))
    bank_name = db.Column(db.String(120))
    bank_branch = db.Column(db.String(120))
    bank_account_number = db.Column(db.String(80))
    momo_number = db.Column(db.String(40))
    email = db.Column(db.String(160))
    basic_salary = db.Column(db.Float, default=0)
    transport_allowance = db.Column(db.Float, default=0)
    housing_allowance = db.Column(db.Float, default=0)
    # Dedicated earnings columns for the ACS/VBA payslip shape.
    medical_allowance = db.Column(db.Float, default=0)
    # "MEALS" (ACS RAW DATA column L): a taxable cash allowance with its own
    # column — folding it into other_allowances destroyed the audit trail the
    # source sheet keeps.
    meal_allowance = db.Column(db.Float, default=0)
    productivity_bonus = db.Column(db.Float, default=0)
    # One-off end-of-year/13th-month bonus — kept separate from the monthly
    # productivity bonus; both share the ANNUAL concession cap on StatutoryRate.
    end_of_year_bonus = db.Column(db.Float, default=0)
    overtime_hours = db.Column(db.Float, default=0)
    overtime_pay = db.Column(db.Float, default=0)
    # Where overtime_pay came from: 'manual' (typed/imported lump sum — the
    # ACS model, RAW DATA column J) or 'computed' (hours x WageRateProfile
    # rate, the raw-hours path). Lets the hours-based engine replace the lump
    # sum later without a schema change; the overtime TAX split is always
    # computed from the amount either way.
    overtime_source = db.Column(db.String(20), default="manual")
    other_allowances = db.Column(db.Float, default=0)
    # Arrears/back-pay for prior periods, sourced from the upload. Joins this
    # period's taxable gross and is taxed normally — no deferred treatment.
    pay_difference = db.Column(db.Float, default=0)
    gross_pay = db.Column(db.Float, default=0)
    paye = db.Column(db.Float, default=0)
    ssnit = db.Column(db.Float, default=0)
    # Employer SSF (13% of basic) — not a payslip deduction; persisted for the
    # Wages Sheet export and employer remittance figures.
    ssf_employer = db.Column(db.Float, default=0)
    # Calculator outputs previously discarded, persisted for the GRA schedule:
    # concessionary overtime/bonus tax components, the bonus excess that joins
    # ordinary taxable income, and the chargeable income itself.
    overtime_tax = db.Column(db.Float, default=0)
    bonus_tax = db.Column(db.Float, default=0)
    bonus_excess = db.Column(db.Float, default=0)
    taxable_income = db.Column(db.Float, default=0)
    # Derived figures — always computed from basic salary and the active
    # StatutoryRate, never read from an upload.
    net_basic_wage = db.Column(db.Float, default=0)
    annual_salary = db.Column(db.Float, default=0)
    annual_salary_15pct = db.Column(db.Float, default=0)
    tier_2_pension = db.Column(db.Float, default=0)
    # "PF FUND / EMPLOYEE" (ACS RAW DATA column AA): a pre-tax deduction —
    # it reduces taxable income before PAYE as well as net pay.
    pf_fund_employee = db.Column(db.Float, default=0)
    # Actual employer PF is a company cost. Tax-allowable employee PF and
    # approved relief are separate calculation snapshots, never inferred later
    # from a mutable employee record when exporting a completed payroll.
    pf_fund_employer = db.Column(db.Float, default=0)
    pf_allowable_employee = db.Column(db.Float, default=0)
    pf_employer_taxable = db.Column(db.Float, default=0)
    tax_relief_applied = db.Column(db.Float, default=0)
    overtime_ordinary_pay = db.Column(db.Float, default=0)
    pensionable_salary = db.Column(db.Float, default=0)
    ssnit_remittance = db.Column(db.Float, default=0)
    tier_2_remittance = db.Column(db.Float, default=0)
    deductions_policy_version = db.Column(db.Integer, nullable=False, default=0)
    loan_deduction = db.Column(db.Float, default=0)
    # Cash advanced to the worker with this payroll — opposite cash direction
    # to loan_deduction (adds to net pay, not taxable income).
    loan_advance = db.Column(db.Float, default=0)
    # Post-tax deductions with their own ACS RAW DATA columns (AC welfare,
    # AE IOU) — kept separate from other_deductions (AD) for the audit trail.
    welfare_deduction = db.Column(db.Float, default=0)
    iou_deduction = db.Column(db.Float, default=0)
    # Union (ICU) dues for raw-hours union members: 3% of basic, derived (never
    # uploaded), post-tax. Its own column so the union-distribution export and
    # the ICU tie-out validation have an auditable per-worker figure; 0 for
    # standard/non-member rows.
    icu_dues = db.Column(db.Float, default=0)
    other_deductions = db.Column(db.Float, default=0)
    total_deductions = db.Column(db.Float, default=0)
    net_pay = db.Column(db.Float, default=0)
    validation_status = db.Column(db.String(40), default="OK")
    warning_notes = db.Column(db.Text)

    # Revocation counter for the no-login payslip link (app/distribution/tokens.py).
    # A payslip token carries the value this column held when it was issued; the
    # link is honoured only while the two still match. Incrementing the column is
    # therefore what revocation *is* — it invalidates every link already sent for
    # this payslip without touching the signing key or anyone else's link.
    #
    # A signed token is otherwise irrevocable by construction: it is not stored
    # anywhere, so before this column the only way to withdraw a mis-sent link
    # was to wait out its expiry. Per-item, because "this worker's payslip went
    # to the wrong number" is a per-worker problem.
    payslip_token_version = db.Column(db.Integer, nullable=False, default=0)

    payroll_run = db.relationship("PayrollRun", back_populates="items")
    employee = db.relationship("Employee")


class PaymentVoucher(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    payroll_run_id = db.Column(db.Integer, db.ForeignKey("payroll_run.id"))
    voucher_number = db.Column(db.String(80), unique=True, nullable=False)
    total_amount = db.Column(db.Float, default=0)
    gross_payroll = db.Column(db.Float, default=0)
    total_deductions = db.Column(db.Float, default=0)
    net_amount_payable = db.Column(db.Float, default=0)
    prepared_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    reviewed_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    approved_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    status = db.Column(db.String(40), default="Pending Payment")
    created_at = db.Column(db.DateTime, default=utc_now)
    date_approved = db.Column(db.DateTime)
    date_paid = db.Column(db.DateTime)

    payroll_run = db.relationship("PayrollRun", back_populates="voucher")
    preparer = db.relationship("User", foreign_keys=[prepared_by])
    reviewer = db.relationship("User", foreign_keys=[reviewed_by])
    approver = db.relationship("User", foreign_keys=[approved_by])


class Remittance(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    payroll_run_id = db.Column(db.Integer, db.ForeignKey("payroll_run.id"))
    remittance_type = db.Column(db.String(20), nullable=False)
    amount_due = db.Column(db.Float, default=0)
    due_date = db.Column(db.Date)
    status = db.Column(db.String(40), default="Pending")
    date_paid = db.Column(db.Date)
    payment_reference = db.Column(db.String(120))
    notes = db.Column(db.Text)

    payroll_run = db.relationship("PayrollRun", back_populates="remittances")


class Expense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(180))
    expense_date = db.Column(db.Date, nullable=False)
    category = db.Column(db.String(80), nullable=False)
    description = db.Column(db.String(255), nullable=False)
    amount = db.Column(db.Float, default=0)
    payment_method = db.Column(db.String(80))
    # Free-text context the one-line ``description`` cannot hold (who authorised
    # it, which site, why it was unusual). Optional.
    notes = db.Column(db.Text)
    receipt_reference = db.Column(db.String(120))
    # Legacy single-filename column from the operator-side expense form, which
    # never had an upload path wired and so is NULL everywhere. Uploaded receipts
    # live in ExpenseReceipt (below), which carries the metadata a stored file
    # actually needs. Kept so existing rows and queries stay valid.
    receipt_attachment = db.Column(db.String(255))
    paid_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    approved_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    client_company_id = db.Column(db.Integer, db.ForeignKey("client_company.id"))
    payroll_run_id = db.Column(db.Integer, db.ForeignKey("payroll_run.id"))
    status = db.Column(db.String(40), default="Pending")
    recorded_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    created_at = db.Column(db.DateTime, default=utc_now)

    recorder = db.relationship("User", foreign_keys=[recorded_by])
    payer = db.relationship("User", foreign_keys=[paid_by])
    expense_approver = db.relationship("User", foreign_keys=[approved_by])
    client_company = db.relationship("ClientCompany")
    payroll_run = db.relationship("PayrollRun")
    # One receipt per expense (uselist=False): the expense form has a single
    # attachment control, and "the receipt for this expense" is how the UI and
    # the routes talk about it. The FK is unique, so that is enforced by the
    # schema rather than by convention. delete-orphan cascades the row when the
    # expense goes; the stored *file* is removed explicitly by the delete route,
    # which is the only place that can reach the storage backend.
    receipt = db.relationship(
        "ExpenseReceipt",
        back_populates="expense",
        uselist=False,
        cascade="all, delete-orphan",
    )


class ExpenseReceipt(db.Model):
    """An uploaded receipt file backing one expense.

    The row holds *metadata*; the bytes live in whatever
    :mod:`app.storage` backend is configured, addressed by ``storage_key``.
    That key is deliberately not a filesystem path — it stays valid when the
    backend moves to Supabase Storage.

    ``original_filename`` is what the user uploaded, kept only to name the
    download; it is never used to build a path (the stored key is uuid-based),
    so a hostile filename cannot reach the filesystem.
    """

    id = db.Column(db.Integer, primary_key=True)
    # Unique: one receipt per expense, enforced in the schema.
    expense_id = db.Column(
        db.Integer,
        db.ForeignKey("expense.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    # Denormalised from the parent expense so a receipt can be tenant-scoped
    # (and isolation-tested) without a join, exactly like the other tenant-owned
    # models in app/tenancy.py. Set from the expense on upload, never from input.
    client_company_id = db.Column(
        db.Integer, db.ForeignKey("client_company.id"), nullable=False, index=True
    )
    original_filename = db.Column(db.String(255), nullable=False)
    storage_key = db.Column(db.String(400), nullable=False)
    content_type = db.Column(db.String(100), nullable=False)
    byte_size = db.Column(db.Integer, nullable=False, default=0)
    uploaded_at = db.Column(db.DateTime, default=utc_now, nullable=False)
    uploaded_by = db.Column(db.Integer, db.ForeignKey("user.id"))

    expense = db.relationship("Expense", back_populates="receipt")
    client_company = db.relationship("ClientCompany")
    uploader = db.relationship("User", foreign_keys=[uploaded_by])

    @property
    def is_image(self):
        """True when the browser can render this inline as a preview."""
        return (self.content_type or "").lower().startswith("image/")


class Proposal(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    client_company_id = db.Column(db.Integer, db.ForeignKey("client_company.id"))
    title = db.Column(db.String(180), nullable=False)
    service_summary = db.Column(db.Text, nullable=False)
    proposed_amount = db.Column(db.Float, default=0)
    status = db.Column(db.String(40), default="Draft")
    drafted_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    created_at = db.Column(db.DateTime, default=utc_now)

    client_company = db.relationship("ClientCompany", back_populates="proposals")
    drafter = db.relationship("User")


class ImportBatch(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    client_company_id = db.Column(db.Integer, db.ForeignKey("client_company.id"))
    payroll_month = db.Column(db.String(20), nullable=False)
    payroll_year = db.Column(db.Integer, nullable=False)
    uploaded_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    uploaded_at = db.Column(db.DateTime, default=utc_now)
    original_filename = db.Column(db.String(255))
    import_mode = db.Column(db.String(40), default="single_client")
    source_sheet_name = db.Column(db.String(160))
    status = db.Column(db.String(40), default="Previewed")
    total_rows = db.Column(db.Integer, default=0)
    valid_rows = db.Column(db.Integer, default=0)
    invalid_rows = db.Column(db.Integer, default=0)
    total_workers = db.Column(db.Integer, default=0)
    gross_total = db.Column(db.Float, default=0)
    net_total = db.Column(db.Float, default=0)
    paye_total = db.Column(db.Float, default=0)
    ssnit_total = db.Column(db.Float, default=0)
    validation_summary = db.Column(db.Text)
    payload_json = db.Column(db.Text)
    payroll_run_id = db.Column(db.Integer, db.ForeignKey("payroll_run.id"))

    client_company = db.relationship("ClientCompany")
    uploader = db.relationship("User")
    payroll_run = db.relationship("PayrollRun")


class AuditTrail(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    user_role = db.Column(db.String(40))
    action = db.Column(db.String(120), nullable=False)
    related_record_type = db.Column(db.String(80))
    related_record_id = db.Column(db.Integer)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utc_now)

    user = db.relationship("User")


# ---------------------------------------------------------------------------
# Domain events + in-app notifications (Payrolla Phase 6).
# DomainEvent is an APPEND-ONLY business event log — richer and more structured
# than AuditTrail (a typed event_type + JSON payload, scoped to a tenant). It is
# never updated or deleted in the app. Notifications are the per-user in-app
# fan-out of an event; each is owned by one recipient User and marked read on
# that user's own timeline.
# ---------------------------------------------------------------------------


class DomainEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    event_type = db.Column(db.String(80), nullable=False, index=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    actor_role = db.Column(db.String(40))
    # The tenant this event belongs to. NULL means a platform-plane event that
    # is not tied to a single client company.
    client_company_id = db.Column(
        db.Integer, db.ForeignKey("client_company.id"), index=True
    )
    subject_type = db.Column(db.String(80))
    subject_id = db.Column(db.Integer)
    summary = db.Column(db.Text)
    payload = db.Column(db.Text)  # JSON string, optional structured detail
    created_at = db.Column(db.DateTime, default=utc_now, index=True)

    actor = db.relationship("User")
    client_company = db.relationship("ClientCompany")


class Notification(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    # Tenant context for filtering/reporting; NULL for platform-plane notices.
    client_company_id = db.Column(db.Integer, db.ForeignKey("client_company.id"))
    event_id = db.Column(db.Integer, db.ForeignKey("domain_event.id"))
    title = db.Column(db.String(160), nullable=False)
    body = db.Column(db.Text)
    level = db.Column(db.String(16), nullable=False, default="info")  # info|success|warning
    read_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utc_now, index=True)

    user = db.relationship("User")
    event = db.relationship("DomainEvent")


# ---------------------------------------------------------------------------
# Payslip distribution (multi-channel delivery of payslip breakdowns).
# A PayrollItem IS the payslip; PayslipDelivery records one send attempt of it
# over a channel so failures are visible and retryable, never silently lost.
# ---------------------------------------------------------------------------

DELIVERY_PENDING = "pending"
# Claimed by one worker, provider call in progress. Only a conditional UPDATE
# from pending/failed reaches it, which is what stops two workers sending one row.
DELIVERY_SENDING = "sending"
DELIVERY_SENT = "sent"
DELIVERY_FAILED = "failed"
# The provider may have accepted it (a timeout, or a send that stopped mid-way).
# Never re-sent automatically; settled by a delivery report or an operator.
DELIVERY_UNKNOWN = "unknown"
# An operator cancelled this delivery before it was (re)sent. Terminal: the
# worker never touches a cancelled delivery again (Phase 3 Slice 5).
DELIVERY_CANCELLED = "cancelled"

CHANNEL_SMS = "sms"
CHANNEL_WHATSAPP = "whatsapp"
CHANNEL_EMAIL = "email"
CHANNEL_AUTO = "auto"
# Concrete channels in fallback-preference order (worker-centric: phone first, since
# Workers are reached by momo/phone far more often than email).
DELIVERY_CHANNELS = (CHANNEL_SMS, CHANNEL_WHATSAPP, CHANNEL_EMAIL)


class PayslipDelivery(db.Model):
    # Composite indexes back two hot paths:
    #  * the retry sweep runs every worker poll and filters
    #    (status == failed AND next_retry_at IS NOT NULL) over the whole table;
    #  * _latest_delivery looks a delivery up by (payroll_item_id, channel) once
    #    per item during a send. Unique since the SMS work: one row per payslip
    #    per channel, so two workers can never each insert their own and send.
    __table_args__ = (
        db.Index("ix_payslip_delivery_status_next_retry", "status", "next_retry_at"),
        db.UniqueConstraint(
            "payroll_item_id", "channel", name="uq_payslip_delivery_item_channel"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    payroll_item_id = db.Column(
        db.Integer, db.ForeignKey("payroll_item.id"), nullable=False, index=True
    )
    payroll_run_id = db.Column(
        db.Integer, db.ForeignKey("payroll_run.id"), nullable=False, index=True
    )
    # The batch that last (re)sent this delivery, so history/investigation can
    # attribute a delivery to the operator who initiated it and filter by batch
    # (Phase 3 Slice 6). NULL for deliveries created before this column existed.
    distribution_batch_id = db.Column(
        db.Integer, db.ForeignKey("distribution_batch.id"), index=True
    )
    channel = db.Column(db.String(16), nullable=False, default=CHANNEL_SMS)
    recipient = db.Column(db.String(120))
    status = db.Column(db.String(16), nullable=False, default=DELIVERY_PENDING)
    provider = db.Column(db.String(64))
    # Provider's own message id + async delivery-receipt status (Phase 4, Slice 4).
    # `status` above is our send outcome (accepted by the provider); these capture
    # the later handset confirmation the provider posts back via webhook.
    provider_message_id = db.Column(db.String(128), index=True)
    provider_status = db.Column(db.String(32))
    # When the report last applied happened, by the provider's clock. Reports can
    # arrive out of order, so an older one is ignored.
    provider_status_at = db.Column(db.DateTime)
    delivered_at = db.Column(db.DateTime)
    error = db.Column(db.String(512))
    attempts = db.Column(db.Integer, nullable=False, default=0)
    sent_at = db.Column(db.DateTime)
    # When set (and in the past), an automatic retry of this failed delivery is
    # due. Cleared on success; left NULL once the retry limit is exhausted, which
    # is how "final failure" is distinguished from "will retry" (Phase 3 Slice 3).
    next_retry_at = db.Column(db.DateTime)
    # Message parts the provider billed for the last send, when it reports them.
    units = db.Column(db.Integer)
    # When the current attempt was claimed; a `sending` row older than the
    # stale-claim window is turned `unknown` (see distribution/recovery.py).
    claimed_at = db.Column(db.DateTime)
    # Which SMS wording went out. The body itself is never stored.
    template_version = db.Column(db.String(32))
    created_at = db.Column(db.DateTime, default=utc_now)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    payroll_item = db.relationship("PayrollItem")
    payroll_run = db.relationship("PayrollRun")
    distribution_batch = db.relationship("DistributionBatch")


# ---------------------------------------------------------------------------
# Distribution queue (Phase 3, Slice 1).
# A DistributionBatch is one queued "send" or "resend-failed" action for a run,
# created immediately (status=queued) so the request never waits on a network
# send. A worker (in-process thread or a separate `flask distribution-worker`
# process) claims a queued batch and runs the existing distribute_run() against
# it. Claiming locks the row (SELECT ... FOR UPDATE SKIP LOCKED on Postgres) so
# multiple worker processes can safely share the queue without double-sending.
# ---------------------------------------------------------------------------

# A batch waiting for its scheduled time; the worker flips it to queued once due
# (Phase 3 Slice 7). It sits outside the claim path until then.
BATCH_SCHEDULED = "scheduled"
BATCH_QUEUED = "queued"
BATCH_RUNNING = "running"
BATCH_COMPLETED = "completed"
BATCH_FAILED = "failed"
BATCH_CANCELLED = "cancelled"

# A batch with pending work that a new enqueue must not duplicate, and that an
# operator may still cancel (before it starts running).
BATCH_PENDING_STATUSES = frozenset({BATCH_SCHEDULED, BATCH_QUEUED, BATCH_RUNNING})


class DistributionBatch(db.Model):
    # claim_next_batch filters status==queued and orders by created_at on every
    # worker poll; a composite lets that filter+sort be served from one index.
    __table_args__ = (
        db.Index("ix_distribution_batch_status_created", "status", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    payroll_run_id = db.Column(
        db.Integer, db.ForeignKey("payroll_run.id"), nullable=False, index=True
    )
    client_company_id = db.Column(
        db.Integer, db.ForeignKey("client_company.id"), nullable=False, index=True
    )
    channel = db.Column(db.String(16), nullable=False, default=CHANNEL_AUTO)
    only_failed = db.Column(db.Boolean, nullable=False, default=False)
    status = db.Column(db.String(16), nullable=False, default=BATCH_QUEUED, index=True)
    initiated_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    initiated_by_role = db.Column(db.String(40))
    total = db.Column(db.Integer)
    sent_count = db.Column(db.Integer)
    failed_count = db.Column(db.Integer)
    # Sends that may have gone out (provider timeout); counted apart from failed.
    unknown_count = db.Column(db.Integer)
    skipped_count = db.Column(db.Integer)
    error = db.Column(db.String(512))
    # When set, the batch runs at/after this time (UTC); it stays `scheduled`
    # until the worker activates it (Phase 3 Slice 7). NULL == run as soon as
    # possible.
    scheduled_for = db.Column(db.DateTime, index=True)
    created_at = db.Column(db.DateTime, default=utc_now, index=True)
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)
    # Worker recovery (Phase 5). The worker name that claimed the batch (for the
    # dashboard/audit trail) and how many times a stuck `running` batch has been
    # requeued after its worker died mid-send. Capped so a poison batch fails
    # instead of looping forever. Both additive; NULL/0 on every existing row.
    claimed_by_worker = db.Column(db.String(120))
    reclaim_count = db.Column(db.Integer, nullable=False, default=0, server_default="0")

    payroll_run = db.relationship("PayrollRun")
    client_company = db.relationship("ClientCompany")
    initiated_by = db.relationship("User")


# Worker liveness (Phase 4 — deployment hardening). One row per named worker
# process, upserted on every poll, so the monitoring dashboard can see an
# external `flask distribution-worker` process (the in-process heartbeat was only
# visible inside the web process). Platform-level operational data, not tenant
# scoped.
WORKER_STATUS_RUNNING = "running"
WORKER_STATUS_STOPPED = "stopped"


class DistributionWorkerHeartbeat(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    worker_name = db.Column(db.String(120), nullable=False, unique=True, index=True)
    host = db.Column(db.String(120))
    pid = db.Column(db.Integer)
    status = db.Column(db.String(16), nullable=False, default=WORKER_STATUS_RUNNING)
    started_at = db.Column(db.DateTime, default=utc_now)
    last_poll_at = db.Column(db.DateTime, default=utc_now, index=True)


class IdempotencyKey(db.Model):
    """Stores the result of a mutating action keyed by a client-supplied nonce, so a
    retried/double-clicked "Send" replays the original response instead of re-sending."""

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(255), nullable=False, unique=True, index=True)
    response_json = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utc_now)


class StatutoryRate(db.Model):
    """One effective-dated version of Ghana's statutory payroll rates.

    A calculation always uses the version active as of the payroll run's
    period — never "whatever's current" — so past runs stay reproducible
    when rates change. Rates live here, never as Python constants (the
    source Excel hardcoded the tax formula into a cell; don't repeat that).

    ``paye_bands_json`` is an ordered list (highest threshold first) of
    ``{"over": t, "rate": r, "base": b}`` entries meaning: if monthly
    taxable income >= t, tax = (taxable - t) * r + b. Income below the
    lowest threshold is untaxed.
    """

    __tablename__ = "statutory_rates"
    # Default versions (bureau_id NULL) are unique by date; a bureau's overrides
    # are unique by date within that bureau. Partial indexes, because Postgres
    # never treats two NULL bureau_ids as equal in a plain unique constraint.
    __table_args__ = (
        db.Index(
            "uq_statutory_rates_default_date", "effective_from", unique=True,
            sqlite_where=db.text("bureau_id IS NULL"),
            postgresql_where=db.text("bureau_id IS NULL"),
        ),
        db.Index(
            "uq_statutory_rates_bureau_date", "bureau_id", "effective_from", unique=True,
            sqlite_where=db.text("bureau_id IS NOT NULL"),
            postgresql_where=db.text("bureau_id IS NOT NULL"),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    effective_from = db.Column(db.Date, nullable=False, index=True)
    # NULL = the default rates every company uses. Set = this bureau's override,
    # used for that bureau's client companies only (see active_for).
    bureau_id = db.Column(
        db.Integer, db.ForeignKey("bureau.id", name="fk_statutory_rates_bureau"), index=True
    )
    ssf_employee_rate = db.Column(db.Float, nullable=False)  # e.g. 0.055
    ssf_employer_rate = db.Column(db.Float, nullable=False)  # e.g. 0.13
    paye_bands_json = db.Column(db.Text, nullable=False)
    # Version 0 reproduces the workbook-era deductions. Version 1 applies
    # documented eligibility checks; seeding/migration activates it alongside
    # the September PAYE version, without editing completed payroll amounts.
    deductions_policy_version = db.Column(db.Integer, nullable=False, default=1, server_default="0")
    ssnit_min_insurable = db.Column(db.Float, nullable=False, default=587.80, server_default="587.80")
    ssnit_max_insurable = db.Column(db.Float, nullable=False, default=69000.0, server_default="69000")
    ssnit_limits_year = db.Column(db.Integer, nullable=False, default=2026, server_default="2026")
    ssnit_min_monthly_remittance = db.Column(db.Float, nullable=False, default=79.40, server_default="79.40")
    provident_fund_tax_limit = db.Column(db.Float, nullable=False, default=0.165, server_default="0.165")
    overtime_qualifying_annual_limit = db.Column(db.Float, nullable=False, default=18000.0, server_default="18000")
    # Concessionary flat-rate treatment under Ghana PAYE — overtime and bonus
    # are taxed separately from the marginal bands, not blended into them.
    overtime_rate_low = db.Column(db.Float, nullable=False, default=0.05)
    overtime_rate_high = db.Column(db.Float, nullable=False, default=0.10)
    # Overtime up to this fraction of basic MONTHLY salary taxes at the low rate.
    overtime_basic_threshold = db.Column(db.Float, nullable=False, default=0.50)
    bonus_rate = db.Column(db.Float, nullable=False, default=0.05)
    # Bonus up to this fraction of ANNUAL basic salary taxes at bonus_rate;
    # the excess joins ordinary taxable income.
    bonus_annual_basic_threshold = db.Column(db.Float, nullable=False, default=0.15)
    # Union (ICU) dues as a fraction of basic wage, deducted post-tax for
    # seeded union members only (raw-hours engine). Config, effective-dated
    # like every other rate — never a Python constant. 3% is verified against
    # all 137 members in the DZ Jan-2026 sheet (the MD's earlier "2%" was
    # superseded by the data; confirm in writing before treating as permanent).
    icu_member_rate = db.Column(db.Float, nullable=False, default=0.03)
    # GRA junior-staff gate for the overtime concession: strictly, the 5%/10%
    # flat rates only apply to a qualifying junior employee earning at most
    # this much per month (GHS 18,000/year / 12). We still apply the
    # concession to everyone (matching the client sheet) but WARN on any
    # overtime earner above this, so the exposure is visible and the gate can
    # be tightened later without a rewrite.
    overtime_junior_monthly_threshold = db.Column(
        db.Float, nullable=False, default=1500.0
    )
    notes = db.Column(db.Text)
    created_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    created_at = db.Column(db.DateTime, default=utc_now)
    # Set when a version is edited in place (app.statutory.edit). Editing is
    # refused once an approved or processed run depends on the version.
    updated_at = db.Column(db.DateTime)
    updated_by = db.Column(
        db.Integer, db.ForeignKey("user.id", name="fk_statutory_rates_updated_by")
    )

    creator = db.relationship("User", foreign_keys=[created_by])
    editor = db.relationship("User", foreign_keys=[updated_by])

    @property
    def paye_bands(self):
        import json

        return json.loads(self.paye_bands_json or "[]")

    @classmethod
    def active_for(cls, on_date, bureau_id=None):
        """The rate version in force on ``on_date`` (latest effective_from <= date).

        With ``bureau_id``, the bureau's own overrides compete with the default
        versions: the latest start date wins, and on the same date the bureau's
        version wins. So a newer default (a change in the law) supersedes an
        older override until the bureau overrides it again. Without one, only
        the defaults are considered.
        """
        query = cls.query.filter(cls.effective_from <= on_date)
        if bureau_id is None:
            query = query.filter(cls.bureau_id.is_(None))
            return query.order_by(cls.effective_from.desc()).first()
        query = query.filter(db.or_(cls.bureau_id.is_(None), cls.bureau_id == bureau_id))
        return query.order_by(
            cls.effective_from.desc(),
            db.case((cls.bureau_id.is_(None), 1), else_=0),
        ).first()

    def compute_paye(self, taxable_income):
        """Monthly PAYE for ``taxable_income`` using this version's bands.
        Decimal arithmetic with ROUND_HALF_UP — a marginal result landing
        exactly on a half-pesewa (e.g. 56.125) rounds up, never to-even."""
        from app.money import D, money

        taxable_income = D(taxable_income)
        for band in self.paye_bands:
            over = D(band["over"])
            if taxable_income >= over:
                return money(
                    (taxable_income - over) * D(band["rate"]) + D(band["base"])
                )
        return 0.0

    def compute_overtime_tax(self, overtime_pay, basic_salary):
        """Concessionary overtime tax: the portion up to
        ``overtime_basic_threshold`` of basic MONTHLY salary at the low rate,
        the excess at the high rate. Never enters the marginal bands.
        Full precision inside, rounded once at the end, matching the source
        workbook formulas (per-component rounding disagrees by a pesewa on
        real rows)."""
        from app.money import D, money

        overtime_pay = D(overtime_pay)
        if overtime_pay <= 0:
            return 0.0
        cap = D(basic_salary) * D(self.overtime_basic_threshold)
        low_portion = min(overtime_pay, cap)
        high_portion = max(overtime_pay - cap, D(0))
        return money(
            low_portion * D(self.overtime_rate_low)
            + high_portion * D(self.overtime_rate_high)
        )

    def split_bonus(self, bonus, basic_salary, already_used=0):
        """(concessionary tax, excess) for a one-off bonus: the portion up to
        ``bonus_annual_basic_threshold`` of ANNUAL basic salary is taxed flat
        at ``bonus_rate``; the excess joins ordinary taxable income.

        ``already_used`` is bonus-concession cedis this employee already
        consumed in OTHER payroll runs within the same tax year — the cap is
        annual, not per-run, so what's left here is this run's cap minus
        whatever earlier runs already used. Caller sums that figure (see
        ``bonus_concession_used_ytd`` in payroll_calculations); this assumes
        basic salary doesn't change mid-year, since the cap is derived from
        THIS run's basic salary, not stored separately per tax year."""
        from app.money import D, money

        bonus = D(bonus)
        if bonus <= 0:
            return 0.0, 0.0
        cap = D(basic_salary) * D(12) * D(self.bonus_annual_basic_threshold)
        remaining_cap = max(cap - D(already_used), D(0))
        concession = min(bonus, remaining_cap)
        excess = max(bonus - remaining_cap, D(0))
        return money(concession * D(self.bonus_rate)), money(excess)

    def icu_dues(self, basic_salary, is_member):
        """Union (ICU) dues for a raw-hours worker: ``icu_member_rate`` of the
        basic wage for a seeded member, 0 otherwise. Deducted post-tax and fed
        into the union-distribution cascade. Rate is config, never hardcoded."""
        from app.money import D, money

        if not is_member:
            return 0.0
        return money(D(basic_salary) * D(self.icu_member_rate))


class WageRateProfile(db.Model):
    """Hourly rate for one pay-code category, per client (employee row = override).

    Rates are the client's own pay structure (e.g. the DZ workbook's O.T./rate
    columns) — client-specific numbers entered as data, never hardcoded.
    ``employee_id`` NULL means the client-wide default for that pay code; a row
    with an employee_id overrides the default for that worker only.

    ``category`` drives the statutory treatment of amounts earned under the
    pay code: 'basic' (normal hours — attracts SSF and ordinary PAYE),
    'overtime' (concessionary flat-rate tax), 'bonus' (concessionary up to the
    annual-basic cap), 'allowance' (shift allowances etc. — ordinary taxable
    income, no SSF).
    """

    CATEGORY_BASIC = "basic"
    CATEGORY_OVERTIME = "overtime"
    CATEGORY_BONUS = "bonus"
    CATEGORY_ALLOWANCE = "allowance"
    CATEGORIES = (CATEGORY_BASIC, CATEGORY_OVERTIME, CATEGORY_BONUS, CATEGORY_ALLOWANCE)

    __tablename__ = "wage_rate_profiles"
    __table_args__ = (
        db.UniqueConstraint(
            "client_company_id", "employee_id", "pay_code",
            name="uq_wage_rate_scope_code",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    client_company_id = db.Column(
        db.Integer, db.ForeignKey("client_company.id"), nullable=False, index=True
    )
    employee_id = db.Column(
        db.Integer, db.ForeignKey("employee.id"), nullable=True, index=True
    )
    pay_code = db.Column(db.String(20), nullable=False)  # matches RawPayEntry.pay_code
    hourly_rate = db.Column(db.Float, nullable=False)
    category = db.Column(db.String(20), nullable=False, default=CATEGORY_BASIC)
    description = db.Column(db.String(120))  # e.g. "Normal hours", "Saturday OT"
    created_at = db.Column(db.DateTime, default=utc_now)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    client_company = db.relationship("ClientCompany")
    employee = db.relationship("Employee")

    @classmethod
    def profile_for(cls, client_company_id, employee_id, pay_code):
        """Employee-specific profile if one exists, else the client default; None if neither."""
        if employee_id is not None:
            override = cls.query.filter_by(
                client_company_id=client_company_id,
                employee_id=employee_id,
                pay_code=pay_code,
            ).first()
            if override:
                return override
        return cls.query.filter_by(
            client_company_id=client_company_id,
            employee_id=None,
            pay_code=pay_code,
        ).first()

    @classmethod
    def rate_for(cls, client_company_id, employee_id, pay_code):
        """Hourly rate resolved via :meth:`profile_for`; None if unconfigured."""
        profile = cls.profile_for(client_company_id, employee_id, pay_code)
        return profile.hourly_rate if profile else None


class RawPayEntry(db.Model):
    """One imported raw-hours line per (payroll run, employee, pay code).

    Stores hours only — gross pay is calculated later by a platform operator,
    so this table deliberately holds no money fields."""

    __tablename__ = "raw_pay_entries"

    id = db.Column(db.Integer, primary_key=True)
    payroll_run_id = db.Column(
        db.Integer, db.ForeignKey("payroll_run.id"), nullable=False
    )
    employee_id_str = db.Column(db.String(20), nullable=False)  # normalised, e.g. "DCL9"
    pay_code = db.Column(db.String(20), nullable=False)  # e.g. "ABNH01"
    hours = db.Column(db.Numeric(8, 2), nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now)

    run = db.relationship("PayrollRun", backref="raw_entries")


class RawUploadArchive(db.Model):
    """The original bytes of a raw-hours upload, preserved for audit.

    Persisted in the database (not the ephemeral import folder — Render's disk
    does not survive a restart) inside the seed-confirm transaction, so seeded
    context can never exist without the workbook it came from. ``sha256`` lets a
    later download verify the bytes were not altered."""

    __tablename__ = "raw_upload_archives"

    id = db.Column(db.Integer, primary_key=True)
    payroll_run_id = db.Column(
        db.Integer, db.ForeignKey("payroll_run.id"), nullable=False, index=True
    )
    filename = db.Column(db.String(255))
    content = db.Column(db.LargeBinary, nullable=False)
    sha256 = db.Column(db.String(64), nullable=False)
    upload_kind = db.Column(db.String(10))  # 'seed' | 'thin'
    created_at = db.Column(db.DateTime, default=utc_now)

    payroll_run = db.relationship("PayrollRun")


# ---------------------------------------------------------------------------
# Access requests: a company applying through the public landing page. The
# operator reviews it on the Clients page; approving it creates the
# ClientCompany (linked here) and then invites the contact as client admin.
# ---------------------------------------------------------------------------

ACCESS_NEW = "new"
ACCESS_CONTACTED = "contacted"
ACCESS_APPROVED = "approved"
ACCESS_DECLINED = "declined"
ACCESS_STATUSES = (ACCESS_NEW, ACCESS_CONTACTED, ACCESS_APPROVED, ACCESS_DECLINED)
# Requests still waiting on an operator decision.
ACCESS_OPEN_STATUSES = (ACCESS_NEW, ACCESS_CONTACTED)


class AccessRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    company_name = db.Column(db.String(160), nullable=False)
    contact_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(160), nullable=False)
    phone = db.Column(db.String(40))
    location = db.Column(db.String(120))
    # A band, not a count: applicants estimate, and the band is what pricing uses.
    employee_band = db.Column(db.String(20))
    interest = db.Column(db.String(20), nullable=False, default="web")  # web|desktop|both
    # "company" (wants its own payroll run) or "bureau" (runs payroll for other
    # companies, so it is approved as a payroll bureau). See app/bureaus.py.
    account_type = db.Column(db.String(20), nullable=False, default="company", server_default="company")
    message = db.Column(db.Text)
    status = db.Column(db.String(20), nullable=False, default=ACCESS_NEW, index=True)
    decline_reason = db.Column(db.String(255))
    client_company_id = db.Column(db.Integer, db.ForeignKey("client_company.id"))
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    reviewed_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utc_now, index=True)

    client_company = db.relationship("ClientCompany")
    reviewed_by = db.relationship("User")

    @property
    def is_open(self):
        return self.status in ACCESS_OPEN_STATUSES


class DesktopLicence(db.Model):
    """Every desktop licence this server has issued: the registry that did not
    exist while licences were signed by hand on one laptop.

    The signed document itself is kept (``document``) so a failed email can be
    resent with the same licence rather than a new one -- a second licence would
    point a second install at an empty data directory.
    """

    __tablename__ = "desktop_licence"

    id = db.Column(db.Integer, primary_key=True)
    license_id = db.Column(db.String(40), nullable=False, unique=True)
    install_id = db.Column(db.String(64), nullable=False)
    firm_name = db.Column(db.String(160), nullable=False)
    plan = db.Column(db.String(40), nullable=False)
    expires_on = db.Column(db.Date, nullable=False)
    max_employees = db.Column(db.Integer, nullable=False)
    document = db.Column(db.Text, nullable=False)
    recipient = db.Column(db.String(160), nullable=False)
    access_request_id = db.Column(
        db.Integer, db.ForeignKey("access_request.id", name="fk_desktop_licence_access_request"),
        index=True)
    issued_by_id = db.Column(db.Integer, db.ForeignKey("user.id", name="fk_desktop_licence_issued_by"))
    issued_at = db.Column(db.DateTime, default=utc_now, nullable=False, index=True)
    emailed_at = db.Column(db.DateTime)
    email_error = db.Column(db.String(255))

    access_request = db.relationship("AccessRequest", backref=db.backref("licences", lazy="dynamic"))
    issued_by = db.relationship("User")

    @property
    def filename(self):
        return f"{self.install_id}.license.json"


# A login is a company user, a bureau user, or Payrolla staff, never a mix. The
# database check (ck_user_one_scope) covers company + bureau; this also refuses
# a bureau role without a bureau and a bureau login with an operator role,
# either of which would put someone on the operator plane unscoped.
@db.event.listens_for(User, "before_insert")
@db.event.listens_for(User, "before_update")
def _user_scope_is_consistent(_mapper, _connection, user):
    from app.bureau_scope import require_bureau_consistency

    require_bureau_consistency(user)


# Every company a demo bureau runs is a demo company, whichever screen made it.
# Without this, a client the demo bureau admin adds through the ordinary "add
# client" form would be a real company: its payslips would really go out, and
# the workspace's Remove would refuse to delete a bureau that still owns it.
@db.event.listens_for(ClientCompany, "before_insert")
@db.event.listens_for(ClientCompany, "before_update")
def _demo_bureau_companies_are_demo(_mapper, connection, company):
    if company.is_demo or company.bureau_id is None:
        return
    bureau_is_demo = connection.scalar(
        db.select(Bureau.is_demo).where(Bureau.id == company.bureau_id)
    )
    if bureau_is_demo:
        company.is_demo = True
