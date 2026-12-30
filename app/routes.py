from calendar import month_name
from datetime import date, datetime
import os
import re

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, or_, text
from sqlalchemy.orm import selectinload

from app import db
from app.audit import record_audit
from app.auth import role_required
from app.permissions import (
    CLIENT_MANAGEMENT_ROLES,
    PLATFORM_OPS_ROLES,
)
from app.tenancy import platform_required
from app.bureau_scope import (
    current_bureau_id,
    is_payrolla_staff,
    operator_query,
    scoped_company_ids,
)
from app.paging import paginate
from app.models import (
    AuditTrail,
    ClientCompany,
    DELIVERY_SENT,
    Employee,
    Expense,
    PaymentVoucher,
    PayrollItem,
    PayrollRun,
    PayslipDelivery,
    Remittance,
    User,
)

from app.payroll_status import APPROVABLE_STATUSES, CLOSED_STATUSES

main_bp = Blueprint("main", __name__)


@main_bp.route("/")
def index():
    # Signed-in users go to their plane's landing (tenant -> Company Dashboard,
    # platform operator -> oversight console); everyone else sees the public
    # public landing, which also carries the access-request form.
    if current_user.is_authenticated:
        from app.tenancy import landing_endpoint

        return redirect(url_for(landing_endpoint()))
    from app.access_requests import render_landing

    return render_landing(sent=request.args.get("sent") == "1")


# Public pages listed in sitemap.xml, by endpoint. An endpoint that is not
# registered (the legal pages before their branch lands) is simply skipped.
SITEMAP_ENDPOINTS = ("main.index", "legal.privacy", "legal.terms", "legal.data_protection")


@main_bp.route("/robots.txt")
def robots_txt():
    site = current_app.config["SITE_URL"]
    body = f"User-agent: *\nAllow: /\n\nSitemap: {site}/sitemap.xml\n"
    response = current_app.response_class(body, mimetype="text/plain")
    response.cache_control.public = True
    response.cache_control.max_age = 86400
    return response


@main_bp.route("/sitemap.xml")
def sitemap_xml():
    from xml.sax.saxutils import escape

    site = current_app.config["SITE_URL"]
    urls = [
        site + url_for(endpoint)
        for endpoint in SITEMAP_ENDPOINTS
        if endpoint in current_app.view_functions
    ]
    entries = "".join(f"  <url><loc>{escape(url)}</loc></url>\n" for url in urls)
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{entries}</urlset>\n"
    )
    response = current_app.response_class(body, mimetype="application/xml")
    response.cache_control.public = True
    response.cache_control.max_age = 86400
    return response


@main_bp.route("/favicon.ico")
def favicon_ico():
    # Browsers and some crawlers ask for /favicon.ico whatever the page says.
    from flask import send_from_directory

    return send_from_directory(
        os.path.join(current_app.static_folder, "img"), "favicon.ico",
        mimetype="image/vnd.microsoft.icon", max_age=604800,
    )


@main_bp.route("/health")
def health():
    return {
        "status": "ok",
        "service": current_app.config.get("SERVICE_SLUG", "payrolla"),
    }


@main_bp.route("/db-health")
@role_required(*PLATFORM_OPS_ROLES)
def db_health_json():
    uri = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    database_type = current_app.config.get("DATABASE_TYPE_LABEL") or db.engine.name.title()
    status = "connected"
    try:
        db.session.execute(text("SELECT 1"))
    except Exception as exc:
        db.session.rollback()
        status = f"error: {exc.__class__.__name__}"

    return {
        "database_type": database_type,
        "status": status,
        "uri_prefix": uri.split(":", 1)[0] + "://" if ":" in uri else "unknown",
    }


@main_bp.route("/admin/db-health")
@role_required(*PLATFORM_OPS_ROLES)
def db_health():
    database_type = current_app.config.get("DATABASE_TYPE_LABEL") or db.engine.name.title()
    sqlite_on_render_warning = (
        db.engine.name == "sqlite" and bool(os.getenv("RENDER"))
    )
    return render_template(
        "db_health.html",
        database_type=database_type,
        database_url_detected=bool(os.getenv("DATABASE_URL")),
        sqlite_on_render_warning=sqlite_on_render_warning,
        counts={
            "users": User.query.count(),
            "clients": ClientCompany.query.count(),
            "employees": Employee.query.count(),
            "payroll_runs": PayrollRun.query.count(),
            "payroll_items": PayrollItem.query.count(),
            "vouchers": PaymentVoucher.query.count(),
            "remittances": Remittance.query.count(),
            "expenses": Expense.query.count(),
            "audit_logs": AuditTrail.query.count(),
        },
    )


@main_bp.route("/dashboard")
@platform_required
def dashboard():
    now = datetime.now()
    valid_months = [month_name[index] for index in range(1, 13)]
    selected_month = request.args.get("month") or now.strftime("%B")
    if selected_month not in valid_months:
        selected_month = now.strftime("%B")
    try:
        selected_year = int(request.args.get("year") or now.year)
    except ValueError:
        selected_year = now.year

    # Every query on this page goes through operator_query: Payrolla staff see
    # the whole book, a bureau's staff see their own clients and nothing else.
    scope = scoped_company_ids()
    current_runs = operator_query(PayrollRun).filter_by(
        month=selected_month,
        year=selected_year,
    ).all()
    from app.analytics import MONTH_INDEX, totals_trend, up_to_period

    # Eager-load the two relationships every figure below walks. Without this,
    # the executive analytics lazy-load employees + runs per company (2N
    # queries); with it the whole dashboard costs three queries no matter how
    # many companies exist.
    all_clients = (
        operator_query(ClientCompany).options(
            selectinload(ClientCompany.employees),
            selectinload(ClientCompany.payroll_runs),
        )
        .order_by(ClientCompany.name)
        .all()
    )
    # The per-client cost rows that used to be built here — one dict per company
    # carrying its cost, its pending count and a truncated cost trend — fed the
    # Company payroll overview table, which is gone. A company's own standing
    # belongs on the company page, and the operator reaches it from Client
    # Companies; rebuilding a ranked slice of that page on the dashboard cost an
    # O(companies x runs) pass on every render to restate it. The eager-load
    # above stays: the executive analytics below walk the same relationships.
    # Book-wide trend for the card header, summed from the same already-loaded
    # relationship the per-client rows use (no additional query).
    portfolio_trend = totals_trend(
        up_to_period(
            [run for client in all_clients for run in client.payroll_runs],
            selected_year,
            selected_month,
        )
    )
    year_query = db.session.query(PayrollRun.year)
    if scope is not None:
        year_query = year_query.filter(PayrollRun.client_company_id.in_(scope))
    known_years = {row[0] for row in year_query.distinct().all() if row[0]}
    known_years.update({now.year - 1, now.year, now.year + 1, selected_year})
    pending_approvals = operator_query(PayrollRun).filter(PayrollRun.status.in_(APPROVABLE_STATUSES)).count()
    warning_count = operator_query(PayrollItem).filter(PayrollItem.validation_status == "Warning").count()

    # Payslip delivery rate for the selected period: distinct workers whose payslip was
    # actually pushed (SMS/WhatsApp/email) over the payslips that were ELIGIBLE to be
    # pushed. This is our differentiator — competitors stop at "payslip available in a
    # portal".
    #
    # The denominator is deliberately the payslips in runs that have reached an
    # approved/processed status, not every payslip in the period. A run still
    # awaiting approval cannot lawfully be distributed, so counting its payslips
    # as undelivered scores Payrolla against work it is not allowed to do yet:
    # a book where every run was submitted this morning reported "0%" — the
    # loudest possible failure — for a period in which nothing had gone wrong.
    # When nothing is eligible yet the rate is None, not zero, for the same
    # reason pct_change returns None against a zero baseline: the ratio is
    # undefined, and a fabricated 0% is worse than an honest dash.
    period_run_ids = [run.id for run in current_runs]
    sendable_runs = [run for run in current_runs if run.status in CLOSED_STATUSES]
    payslips_total = sum(len(run.items) for run in sendable_runs)
    payslips_delivered = (
        db.session.query(PayslipDelivery.payroll_item_id)
        .filter(
            PayslipDelivery.payroll_run_id.in_([run.id for run in sendable_runs]),
            PayslipDelivery.status == DELIVERY_SENT,
        )
        .distinct()
        .count()
        if sendable_runs
        else 0
    )
    delivery_rate = (
        round(payslips_delivered / payslips_total * 100) if payslips_total else None
    )

    # Held payrolls (risk gate). The risk signal, the Risk Queue badge in the
    # page header and the queue page itself all count off the same predicate
    # (app.risk.held_run_criterion) so they cannot disagree, and a release is
    # reflected on the next render with no cache to clear.
    #
    # The count, not risk_summary(): the Held / Recent Runs / Recently Completed
    # *panels* that needed the run objects are gone — three lists of runs on a
    # dashboard, restating what the Risk & action panel, the activity timeline
    # and the company table already say, each with a page of its own to live on.
    # Their queries went with them.
    from app.risk import held_run_count

    held_count = held_run_count()

    # Executive analytics. Computed entirely from `all_clients`, which is
    # already loaded with its employees and runs above — the whole section costs
    # no additional queries, matching the tenant dashboard's "aggregate what you
    # already have" approach.
    #
    # The bundle is a general-purpose one (app.analytics has its own tests for
    # each series); this page renders three of them — the cost trend, the cost
    # ranking and the status mix. `growth_trend` and `top_clients` are computed
    # and not drawn: client growth is a board question rather than a payroll-day
    # one, and top_clients was half of the table `company_rows` replaced.
    from app.analytics import platform_dashboard_analytics
    from app.events import platform_activity
    from app.platform_dashboard import (
        period_scoped_trend,
        platform_kpis,
        platform_risk_signals,
        statutory_summary,
    )

    active_employees = operator_query(Employee).filter_by(status="Active").count()
    # Summed in the database rather than by loading every Expense row — this
    # figure is a single number and the table grows with every client's monthly
    # spend.
    expense_query = db.session.query(func.coalesce(func.sum(Expense.amount), 0.0))
    if scope is not None:
        expense_query = expense_query.filter(Expense.client_company_id.in_(scope))
    total_expenses = expense_query.scalar() or 0.0
    analytics = platform_dashboard_analytics(
        all_clients,
        expense_total=total_expenses,
        active_employees=active_employees,
        cutoff=(selected_year, MONTH_INDEX.get(selected_month, 0)),
    )

    # Hoisted so the KPI band and the raw template variables describe the exact
    # same numbers — computed once, read twice, never two slightly different
    # queries that could drift apart on a future edit.
    total_employees_count = operator_query(Employee).count()
    total_clients_count = operator_query(ClientCompany).count()
    current_month_total = sum(run.total_net_pay for run in current_runs)
    period_label = f"{selected_month} {selected_year}"

    # Rebound BEFORE anything reads it, so the KPI tile and the primary panel's
    # headline figure — the two places this trend's `change` is rendered — both
    # get the period-checked version. See period_scoped_trend: the raw change
    # describes the last two months that HAVE runs, which is not the selected
    # month whenever the selected month is empty.
    portfolio_trend = period_scoped_trend(portfolio_trend, period_label)

    kpis = platform_kpis(
        analytics,
        current_month_total,
        portfolio_trend,
        total_clients_count,
        active_employees,
        total_employees_count,
        total_expenses,
        delivery_rate,
        payslips_delivered,
        payslips_total,
        period_label,
    )
    # Same three counts already driving the KPI band and the header's Risk Queue
    # badge — reshaped, not recomputed, so the panel and those numbers can never
    # disagree.
    from app.access_requests import open_request_count

    from app.permissions import can_manage_statutory
    from app.yearly_rates import outstanding_year

    rates_year = (
        outstanding_year() if is_payrolla_staff() and can_manage_statutory(current_user.role) else None
    )
    risk_signals = platform_risk_signals(
        held_count,
        pending_approvals,
        warning_count,
        awaiting_credentials=len(ClientCompany.ids_awaiting_credentials(
            None if scope is None else [c.id for c in all_clients]
        )),
        # Applications to use Payrolla are Payrolla's to review, not a bureau's.
        new_applications=open_request_count() if is_payrolla_staff() else 0,
        # So are the default rates (app.yearly_rates).
        rates_year=rates_year,
        rates_blocking=rates_year == date.today().year,
    )
    # Combined employee (5.5%) + employer (13%) SSF — the figure actually
    # remitted to SSNIT, not just the worker-side deduction.
    ssnit_payable = sum(
        run.total_ssnit + run.total_ssnit_employer for run in current_runs
    )
    paye_payable = sum(run.total_paye for run in current_runs)

    return render_template(
        "dashboard.html",
        total_employees=total_employees_count,
        active_employees=active_employees,
        total_clients=total_clients_count,
        current_month_total=current_month_total,
        pending_approvals=pending_approvals,
        paye_total=paye_payable,
        ssnit_total=ssnit_payable,
        total_expenses=total_expenses,
        analytics=analytics,
        kpis=kpis,
        risk_signals=risk_signals,
        statutory=statutory_summary(paye_payable, ssnit_payable, period_label),
        # Three entries: enough to see whether anything has happened since the
        # last look, short enough that the panel stays a glance and the audit
        # trail stays the place you go for the record. Capped in the query, not
        # sliced in the template.
        activity=platform_activity(limit=3, company_ids=scope),
        held_count=held_count,
        warning_count=warning_count,
        delivery_rate=delivery_rate,
        payslips_delivered=payslips_delivered,
        payslips_total=payslips_total,
        portfolio_trend=portfolio_trend,
        selected_month=selected_month,
        selected_year=selected_year,
        period_label=period_label,
        month_options=valid_months,
        year_options=sorted(known_years, reverse=True),
        action_required_count=pending_approvals + warning_count,
    )


@main_bp.route("/company")
@login_required
def company_dashboard():
    """Tenant plane landing — the company's executive decision workspace.

    Hard-scoped to ``current_user.client_company_id`` via tenant_query. A platform
    (operator) user has no single company, so they are sent to the oversight
    console instead. The full client interface (payroll runs, payslips,
    employees, etc.) hangs off this landing.

    The route's whole job is to fetch this tenant's rows; every figure, verdict
    and shortcut on the page is assembled by :func:`app.dashboard.company_overview`
    from signals that already exist elsewhere in the app (analytics, the risk
    gate, the lifecycle stepper, the event/audit logs). Four queries here plus
    three bounded ones inside the assembly — the page does not get slower as the
    roster grows.
    """
    from app.dashboard import company_overview
    from app.models import ImportBatch
    from app.tenancy import active_tenant_id, is_platform_context, tenant_query

    if is_platform_context():
        return redirect(url_for("main.dashboard"))

    company = db.session.get(ClientCompany, active_tenant_id())
    if company is None:  # tenant user whose company vanished — deny softly
        flash(f"Your company profile is unavailable. Contact {current_app.config['APP_BRAND_NAME']}.", "warning")
        return redirect(url_for("auth.logout"))

    employees = tenant_query(Employee).all()
    runs = tenant_query(PayrollRun).order_by(PayrollRun.created_at.desc()).all()
    expenses = tenant_query(Expense).all()
    draft_count = (
        tenant_query(ImportBatch)
        .filter(ImportBatch.payroll_run_id.is_(None), ImportBatch.status == "Draft")
        .count()
    )

    return render_template(
        "client/dashboard.html",
        company=company,
        overview=company_overview(
            company,
            runs,
            employees,
            expenses,
            role=getattr(current_user, "role", None),
            draft_count=draft_count,
        ),
    )


@main_bp.route("/clients")
@platform_required
def clients():
    # Paged: the operator client list grows with the business, and a list whose
    # length is a function of the customer count is the thing Phase 3 already
    # took out of the sidebar for the same reason.
    # Server-side, for the same reason the payroll runs filter is: this input
    # used to hide rows in the browser, and the moment the list is paged a match
    # on page 2 reads as "no results".
    search = (request.args.get("q") or "").strip()
    query = operator_query(ClientCompany)
    if search:
        like = f"%{search}%"
        query = query.filter(
            db.or_(
                ClientCompany.name.ilike(like),
                ClientCompany.company_code.ilike(like),
                ClientCompany.contact_person.ilike(like),
                ClientCompany.location.ilike(like),
            )
        )
    page = paginate(query.order_by(ClientCompany.name))
    clients = page.items
    from app.access_requests import INTERESTS, open_requests

    return render_template(
        "clients.html",
        page=page,
        search=search,
        clients=clients,
        # Landing-page applications waiting on a decision; oldest first, because
        # whoever applied first has waited longest.
        access_requests=open_requests() if is_payrolla_staff() else [],
        interests=INTERESTS,
        # One query for the whole page — the per-company property would be an
        # N+1 here. See ClientCompany.ids_awaiting_credentials.
        awaiting_credentials=ClientCompany.ids_awaiting_credentials(
            [c.id for c in clients]
        ),
    )


# --- Client onboarding ------------------------------------------------------
# Creating a company only ever creates the ClientCompany record. Its first login
# is a separate, explicit step on the onboarding page: the operator invites the
# client admin (app.invites), so a company can exist and be edited before anyone
# signs in, and an email outage never blocks onboarding.
#
# A company can also start life as an access request from the landing page
# (app.access_requests). /clients/add?request=<id> prefills the form from it, and
# saving links the request to the new company.

COMPANY_STATUSES = ("Active", "Inactive")

# A company code is an identifier an operator types and quotes, so it is kept to
# an unambiguous shape: A-Z, 0-9 and dashes, 2-20 characters, starting on a
# letter or digit.
COMPANY_CODE_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9-]{1,19}$")


def normalise_company_code(value):
    """Canonical form of a typed company code: uppercase, separators collapsed
    to single dashes, no leading/trailing dash ("contoso  ltd" -> "CONTOSO-LTD")."""
    code = re.sub(r"[\s_]+", "-", str(value or "").strip().upper())
    return re.sub(r"-{2,}", "-", code).strip("-")


def validate_client_form(form, client=None):
    """(values, errors) for a submitted client company form.

    ``values`` is the normalised submission, echoed back verbatim when the form
    is re-rendered so the operator never retypes a long address. ``errors`` maps
    field name -> message; an empty dict means the submission is savable.
    Uniqueness is checked against the database excluding ``client`` itself, so
    editing a company and saving its own name/code back is not a conflict.
    """
    values = {
        "name": (form.get("name") or "").strip(),
        "company_code": normalise_company_code(form.get("company_code")),
        "contact_person": (form.get("contact_person") or "").strip(),
        "email": (form.get("email") or "").strip(),
        "phone": (form.get("phone") or "").strip(),
        "address": (form.get("address") or "").strip(),
        "location": (form.get("location") or "").strip(),
        "service_type": (form.get("service_type") or "").strip(),
        "status": (form.get("status") or "Active").strip(),
        "notes": (form.get("notes") or "").strip(),
    }
    errors = {}
    other_id = client.id if client else -1

    if not values["name"]:
        errors["name"] = "Company name is required."
    elif (
        ClientCompany.query.filter(
            ClientCompany.name == values["name"], ClientCompany.id != other_id
        ).first()
        is not None
    ):
        # Names are unique across the whole platform. A bureau must not learn
        # from this message which other firms' clients exist.
        errors["name"] = (
            f"Another company is already registered as {values['name']}."
            if is_payrolla_staff()
            else "That name can't be used. Add something to tell it apart, such as the town."
        )

    if not values["company_code"]:
        errors["company_code"] = "Company code is required."
    elif not COMPANY_CODE_PATTERN.match(values["company_code"]):
        errors["company_code"] = (
            "Use 2-20 letters, digits or dashes (e.g. CONTOSO or ACME-GH)."
        )
    elif (
        ClientCompany.query.filter(
            ClientCompany.company_code == values["company_code"],
            ClientCompany.id != other_id,
        ).first()
        is not None
    ):
        errors["company_code"] = (
            f"Company code {values['company_code']} is already in use."
            if is_payrolla_staff()
            else "That code can't be used. Choose another."
        )

    # Email is optional, but a typo'd address is worse than a blank one — this is
    # where the client's own onboarding correspondence goes.
    if values["email"] and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", values["email"]):
        errors["email"] = "Enter a valid email address."

    if values["status"] not in COMPANY_STATUSES:
        errors["status"] = "Choose a valid status."

    return values, errors


@main_bp.route("/clients/add", methods=["GET", "POST"])
@role_required(*CLIENT_MANAGEMENT_ROLES)
def add_client():
    return client_form()


@main_bp.route("/clients/<int:client_id>/edit", methods=["GET", "POST"])
@role_required(*CLIENT_MANAGEMENT_ROLES)
def edit_client(client_id):
    client = db.get_or_404(ClientCompany, client_id)
    return client_form(client)


def _source_request(client):
    """The open access request a new company is being created from, if any."""
    if client is not None or not is_payrolla_staff():
        return None
    from app.models import AccessRequest

    raw = request.values.get("request")
    if not raw or not str(raw).isdigit():
        return None
    found = db.session.get(AccessRequest, int(raw))
    return found if found is not None and found.is_open else None


def client_form(client=None):
    source = _source_request(client)
    if request.method == "POST":
        values, errors = validate_client_form(request.form, client)
        # The form came from an access request that someone else has since
        # approved or declined: refuse rather than create an unlinked company.
        if client is None and request.form.get("request") and source is None and is_payrolla_staff():
            errors["_request"] = ("That access request was decided while you were filling this in. "
                                  "Check the Applications list before creating the company.")
        if errors:
            # Re-render at 200 with the submission intact and the messages bound
            # to their fields (the login/employee-form pattern), rather than
            # bouncing to an empty form.
            return render_template(
                "client_form.html", client=client, values=values, errors=errors,
                source_request=source,
            )
        creating = client is None
        if creating:
            # A bureau's new client is the bureau's: set here, never from the form.
            client = ClientCompany(bureau_id=current_bureau_id())
            db.session.add(client)
        client.name = values["name"]
        client.company_code = values["company_code"]
        client.contact_person = values["contact_person"] or None
        client.phone = values["phone"] or None
        client.email = values["email"] or None
        client.address = values["address"] or None
        client.location = values["location"] or None
        client.service_type = values["service_type"] or None
        client.status = values["status"]
        client.notes = values["notes"] or None
        db.session.flush()  # assign client.id before the audit entry references it
        if creating and source is not None:
            from app.access_requests import mark_approved

            mark_approved(source, client)
        if creating and client.bureau_id is None:
            from app.licence_records import start_trial

            start_trial(client, "enterprise", current_user.id)
        record_audit(
            "Client company onboarded" if creating else "Client company updated",
            client,
            f"{client.name} ({client.company_code}) "
            f"{'onboarded' if creating else 'updated'} by {current_user.name}.",
        )
        db.session.commit()
        if creating:
            # A new company lands on its onboarding summary, where the client
            # admin is invited.
            return redirect(url_for("main.client_onboarding", client_id=client.id))
        flash(f"{client.name} updated.", "success")
        return redirect(url_for("main.clients"))

    values = {
        "name": client.name if client else "",
        "company_code": client.company_code if client else "",
        # A blank column is None, and {{ None }} renders as the word "None": the
        # email then failed validation, and the rest saved as the text "None".
        "contact_person": (client.contact_person or "") if client else "",
        "email": (client.email or "") if client else "",
        "phone": (client.phone or "") if client else "",
        "address": (client.address or "") if client else "",
        "location": (client.location or "") if client else "",
        "service_type": (client.service_type or "") if client else "",
        "status": client.status if client else "Active",
        "notes": (client.notes or "") if client else "",
    }
    if source is not None:
        values.update(
            name=source.company_name,
            contact_person=source.contact_name,
            email=source.email,
            phone=source.phone or "",
            location=source.location or "",
            service_type={"web": "Web workspace", "desktop": "Desktop app",
                          "both": "Web workspace and desktop app"}.get(source.interest, ""),
            notes=source.message or "",
        )
    return render_template("client_form.html", client=client, values=values, errors={},
                           source_request=source)


@main_bp.route("/clients/<int:client_id>/onboarding")
@platform_required
def client_onboarding(client_id):
    """The post-creation onboarding summary: what was saved, and the invite.

    Until someone at the company can sign in, the page's job is the invite form
    (app.invites posts to it); after that it shows who was invited and whether
    they have accepted.
    """
    client = db.get_or_404(ClientCompany, client_id)
    return render_onboarding(client)


def render_onboarding(client, invite_errors=None, invite_form=None):
    from app.models import AccessRequest

    logins = (
        User.query.filter_by(client_company_id=client.id).order_by(User.id).all()
    )
    # A bureau's home company signs in through the bureau's staff. Only Payrolla
    # staff see them here: a bureau is kept to its clients' logins.
    from app.bureau_scope import is_payrolla_staff

    bureau_logins = (
        User.query.filter_by(bureau_id=client.bureau_id, disabled_at=None).order_by(User.id).all()
        if client.bureau_home and client.bureau_id is not None and is_payrolla_staff() else []
    )
    source = (
        AccessRequest.query.filter_by(client_company_id=client.id)
        .order_by(AccessRequest.id.desc())
        .first()
    )
    if invite_form is None:
        invite_form = {
            "name": (source.contact_name if source else client.contact_person) or "",
            "email": (source.email if source else client.email) or "",
        }
    return render_template(
        "client_onboarding.html",
        client=client,
        logins=logins,
        bureau_logins=bureau_logins,
        source_request=source,
        invite_form=invite_form,
        invite_errors=invite_errors or {},
    )


@main_bp.route("/clients/<int:client_id>")
@platform_required
def client_detail(client_id):
    client = db.get_or_404(ClientCompany, client_id)
    # The run history grows every month this company stays a customer.
    runs_page = paginate(
        PayrollRun.query.filter_by(client_company_id=client.id).order_by(
            PayrollRun.created_at.desc()
        ),
        per_page=12,
    )
    now = datetime.now()
    current_month = now.strftime("%B")
    current_year = now.year
    previous_month_index = 12 if now.month == 1 else now.month - 1
    previous_year = now.year - 1 if now.month == 1 else now.year
    previous_month = month_name[previous_month_index]
    current_runs = [
        run
        for run in client.payroll_runs
        if run.month == current_month and run.year == current_year
    ]
    previous_runs = [
        run
        for run in client.payroll_runs
        if run.month == previous_month and run.year == previous_year
    ]
    return render_template(
        "client_detail.html",
        client=client,
        runs_page=runs_page,
        current_month=current_month,
        current_year=current_year,
        previous_month=previous_month,
        previous_year=previous_year,
        current_month_payroll=sum(run.total_net_pay for run in current_runs),
        previous_month_payroll=sum(run.total_net_pay for run in previous_runs),
        payroll_status=", ".join({run.status for run in current_runs}) if current_runs else "No run submitted",
        paye_total=sum(run.total_paye for run in current_runs),
        # Combined employee (5.5%) + employer (13%) SSF — the remittable figure.
        ssnit_total=sum(
            run.total_ssnit + run.total_ssnit_employer for run in current_runs
        ),
        pending_approvals=sum(
            1 for run in client.payroll_runs if run.status in APPROVABLE_STATUSES
        ),
        validation_warnings=sum(run.warning_count for run in client.payroll_runs),
    )


@main_bp.route("/search")
@platform_required
def search():
    from app.page_search import find_pages, operator_records

    q = request.args.get("q", "").strip()[:100]
    pages = []
    clients = []
    employees = []
    items = []
    if q:
        like = f"%{q}%"
        # Pages first: "paye" or "upload" means a task, not a record.
        pages = find_pages(q)
        clients, employees = operator_records(q)
        items = (
            operator_query(PayrollItem).filter(
                or_(
                    PayrollItem.full_name.ilike(like),
                    PayrollItem.staff_id.ilike(like),
                )
            )
            .order_by(PayrollItem.id.desc())
            .limit(50)
            .all()
        )
    return render_template("search_results.html", q=q, pages=pages, clients=clients,
                           employees=employees, items=items)


@main_bp.route("/search/suggest")
@platform_required
def search_suggest():
    """What the top-bar search box offers while typing (static/search.js)."""
    from flask import jsonify

    from app.page_search import suggestions

    return jsonify(suggestions(request.args.get("q")))
