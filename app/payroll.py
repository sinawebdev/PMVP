import json
import os
import math
import tempfile
from datetime import datetime, timezone

from sqlalchemy.orm import joinedload, selectinload

from flask import (
    Blueprint,
    current_app,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_login import current_user

from app import db, pension_files
from app.audit import record_audit
from app.auth import role_required
from app.permissions import (
    APPROVAL_ROLES,
    CALCULATE_ROLES,
    DELETE_ROLES,
    EDIT_FIGURES_ROLES,
    MARK_PROCESSED_ROLES,
    PAYROLL_IMPORT_ROLES,
    PAYROLL_ROLES,
    SUBMIT_APPROVAL_ROLES,
    WAGE_RATE_ROLES,
    can_approve_run,
    can_calculate_run,
    can_delete_run,
    can_distribute_run,
    can_edit_run_figures,
    can_manage_wage_rates,
    can_mark_run_processed,
    can_operate_payroll,
    can_reject_run,
    can_submit_run_for_approval,
    can_use_raw_engine,
)
from app.htmx_utils import wants_htmx, with_toast
from app.tenancy import platform_required
from app.bureau_scope import operator_query
from app.excel_utils import (
    allowed_excel_file,
    calculate_status_breakdown,
    calculate_worker_stats,
    employer_for_run,
    extract_payroll_sheet,
    export_bank_listing,
    export_gra_paye_schedule,
    export_payroll_run,
    export_wages_sheet,
    export_import_error_report,
    mapping_conflicts,
    match_client_sheet,
    normalize_company_key,
    operator_employer_name,
    payroll_sheet_candidates,
    workbook_sheet_names,
)
from app.models import (
    DELIVERY_SENT,
    ClientCompany,
    Employee,
    Expense,
    ImportBatch,
    PayrollItem,
    PayrollRun,
    PayslipDelivery,
    RawPayEntry,
    RawUploadArchive,
    WageRateProfile,
)
from app.payroll_status import (
    ACTION_APPROVE,
    ACTION_AWAIT_RISK,
    ACTION_CALCULATE,
    ACTION_DISTRIBUTE,
    ACTION_MARK_PROCESSED,
    ACTION_REVIEW_HOLD,
    ACTION_SUBMIT,
    APPROVABLE_STATUSES,
    APPROVED,
    DELETABLE_STATUSES,
    DRAFT,
    HELD,
    PENDING_APPROVAL,
    PENDING_STATUSES,
    PROCESSED,
    REJECTED,
    RISK_GATED_STATUSES,
    recommended_action_for,
)
from app.pdf_service import generate_payslip_pdf
from app.raw_engine.detection import looks_like_raw_hours
from app.raw_import import normalise_emp_id
from app.spreadsheet_uploads import (
    SpreadsheetValidationError,
    assert_workbook_within_limits,
    validate_spreadsheet_upload,
)
from app.validators import collect_blocking_errors, validate_payroll_rows

payroll_bp = Blueprint("payroll", __name__, url_prefix="/payroll")


def crossref_employee_records(client_id, mapped_rows):
    """Compare a payroll file's staff IDs against the client's active employee roster.

    Returns ``(unregistered, no_contact)`` — both non-blocking warnings:
      * unregistered: normalised staff IDs in the file with no roster record yet.
        They import fine but cannot receive payslips until their record is created.
      * no_contact: active roster employees present in the file with no usable
        contact (``Employee.has_contact``), so distribution is unavailable for them.
    Contact details for distribution always come from the roster, never the upload.
    """
    file_ids = {
        normalise_emp_id(row.get("staff_id"))
        for row in mapped_rows
        if row.get("staff_id")
    }
    file_ids.discard("")
    db_employees = {
        e.staff_id: e
        for e in Employee.query.filter_by(
            client_company_id=client_id, status="Active"
        ).all()
    }
    unregistered = sorted(file_ids - set(db_employees.keys()))
    no_contact = sorted(
        (
            {"staff_id": e.staff_id, "name": e.full_name}
            for e in db_employees.values()
            if e.staff_id in file_ids and not e.has_contact
        ),
        key=lambda r: r["name"] or r["staff_id"],
    )
    return unregistered, no_contact


def save_import_session(payload):
    batch = db.session.get(ImportBatch, int(payload["import_batch_id"]))
    batch.payload_json = json.dumps(payload, indent=2)
    db.session.commit()
    return str(batch.id)


def parse_import_id_or_404(import_id):
    """The <import_id> URL segment as an int, or a 404 — a non-numeric id is
    a bad URL, not a server error (bare int() raised ValueError -> 500)."""
    from flask import abort

    try:
        return int(import_id)
    except (TypeError, ValueError):
        abort(404)


def load_import_session(import_id):
    batch = db.get_or_404(ImportBatch, parse_import_id_or_404(import_id))
    return json.loads(batch.payload_json or "{}")


def summarize_import(mapped_rows, validation):
    # A row warning is a notice, not a failure. Confirming creates an item for
    # every row, or refuses the whole upload (collect_blocking_errors), so no
    # single row is ever left out. Counting warned rows as invalid made the
    # preview say "1 row failed, 0 will import" and then import it.
    return {
        "total_rows": len(mapped_rows),
        "valid_rows": len(mapped_rows),
        "invalid_rows": 0,
        "gross_total": sum(float(row.get("gross_pay") or 0) for row in mapped_rows),
        "net_total": sum(float(row.get("net_pay") or 0) for row in mapped_rows),
        "paye_total": sum(float(row.get("paye") or 0) for row in mapped_rows),
        "ssnit_total": sum(float(row.get("ssnit") or 0) for row in mapped_rows),
        "deductions_total": sum(float(row.get("total_deductions") or 0) for row in mapped_rows),
    }


def has_duplicate_payroll(client_id, month, year):
    return (
        PayrollRun.query.filter_by(
            client_company_id=client_id,
            month=month,
            year=int(year),
        ).first()
        is not None
    )


def distributed_run_ids(run_ids):
    """Set of run ids that have at least one SENT payslip — the 'Distributed'
    lifecycle signal. One query for the whole page (N+1-free) so the runs list
    can render each run's progress stepper without a per-row lookup."""
    if not run_ids:
        return set()
    return {
        row[0]
        for row in db.session.query(PayslipDelivery.payroll_run_id)
        .filter(
            PayslipDelivery.payroll_run_id.in_(run_ids),
            PayslipDelivery.status == DELIVERY_SENT,
        )
        .distinct()
        .all()
    }


def replace_existing_runs(client_id, month, year):
    """Hard-delete every existing run for (client, month, year) ahead of a
    confirmed replacement import. All-or-nothing: if any existing run is not
    deletable, nothing is deleted and the reason is returned. Does not commit
    (the surrounding confirm flow owns the transaction, so a failed import
    also rolls the deletions back)."""
    existing_runs = PayrollRun.query.filter_by(
        client_company_id=client_id, month=month, year=int(year)
    ).all()
    for run in existing_runs:
        blockers = payroll_run_delete_blockers(run)
        if blockers:
            return False, f"run #{run.id} ({run.status}) is not deletable: " + "; ".join(blockers)
    for run in existing_runs:
        ok, reason = hard_delete_payroll_run(run)
        if not ok:  # pragma: no cover - blockers already checked above
            return False, reason
    return True, None


def save_temporary_upload(file_storage):
    """Render files are ephemeral; uploaded workbooks are saved only long enough to parse.

    The single choke point for standard payroll uploads, so both gates live here
    rather than in each calling route: type/size before the bytes are written,
    and the zip-bomb check after, while the file is still unparsed. Raises
    :class:`~app.spreadsheet_uploads.SpreadsheetValidationError`, which the
    callers turn into a flash — the extension is no longer taken on trust from
    the filename (``allowed_excel_file`` alone let a renamed file straight
    through to the parser).
    """
    safe_name, extension, _size = validate_spreadsheet_upload(file_storage)
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=extension)
    handle.close()
    file_storage.stream.seek(0)
    file_storage.save(handle.name)
    try:
        assert_workbook_within_limits(handle.name)
    except SpreadsheetValidationError:
        os.unlink(handle.name)
        raise
    return handle.name


def match_client_for_sheet(sheet_name, clients):
    for client in clients:
        if match_client_sheet(client.name, [sheet_name]):
            return client
    return None


def is_consolidated_sheet(sheet_name):
    normalized = normalize_company_key(sheet_name, strip_suffix=False)
    return normalized.startswith("consolidated") or normalized.startswith("mixed")


def build_run_payload_from_extraction(
    extraction,
    mapped_rows,
    file_path,
    source_filename,
    client,
    month,
    year,
    known_names,
    detected_company_name=None,
):
    # Company detection is fully retired. Payrolla already knows the company from
    # the selected/matched client at upload time, and the old free-text Excel
    # scan (detect_company_name, which produced false positives such as the
    # "GH CARD" column header) is gone. PayrollRun.detected_company_name is
    # deliberately left null: it no longer represents anything and will be
    # dropped in a future schema cleanup rather than repurposed into the client
    # name. See investigation 02 (company architecture).
    detected_company_name = None
    validation = validate_payroll_rows(mapped_rows, client, month, year, detected_company_name)
    # Mapping conflicts surface on the preview as warnings and hard-stop the
    # confirm — same split as the §8 row-level checks.
    validation.setdefault("summary_warnings", []).extend(
        extraction.get("mapping_errors", [])
    )
    import_summary = summarize_import(mapped_rows, validation)
    worker_stats = calculate_worker_stats(mapped_rows)
    status_breakdown = calculate_status_breakdown(mapped_rows)
    return {
        "mode": "single_client",
        "source_filename": os.path.basename(source_filename),
        "matched_sheet_name": extraction["sheet_name"],
        "detected_header_row": extraction["detected_header_row"],
        "client_company_id": client.id,
        "client_company_name": client.name,
        "month": month,
        "year": year,
        "columns": extraction["columns"],
        "mapping": extraction["mapping"],
        "mapping_errors": extraction.get("mapping_errors", []),
        "unmapped_columns": [column for column, field in extraction["mapping"].items() if field == "unmapped"],
        "preview_rows": extraction["preview_rows"],
        "mapped_rows": mapped_rows,
        "worker_stats": worker_stats,
        "status_breakdown": status_breakdown,
        "import_summary": import_summary,
        "detected_company_name": detected_company_name,
        "validation": validation,
    }


def build_single_payload(file_path, source_filename, client, month, year, selected_sheet_name=None):
    sheet_names = workbook_sheet_names(file_path)
    candidates = payroll_sheet_candidates(file_path)
    current_app.logger.info(
        "Smart Excel Import Engine: workbook sheets=%s selected_client=%s candidates=%s",
        sheet_names,
        client.name,
        candidates,
    )
    if not candidates:
        return None, "No valid payroll rows were found. Please check the selected sheet, header row, or Excel format."

    matched_sheet_name = selected_sheet_name or match_client_sheet(
        client.name, [candidate["sheet_name"] for candidate in candidates]
    )
    if not matched_sheet_name and len(candidates) == 1:
        matched_sheet_name = candidates[0]["sheet_name"]
    if not matched_sheet_name:
        available = ", ".join(candidate["sheet_name"] for candidate in candidates)
        return None, f"No matching payroll sheet found for selected client company. Available payroll-looking sheets are: {available}"

    extraction = extract_payroll_sheet(file_path, matched_sheet_name)
    mapped_rows = extraction["mapped_rows"]
    if not mapped_rows:
        current_app.logger.warning(
            "Smart Excel Import Engine extracted 0 rows from sheet=%s file=%s",
            matched_sheet_name,
            source_filename,
        )
        return None, f"No valid worker rows extracted from sheet '{matched_sheet_name}'. Check that the header row contains recognizable payroll column names."

    # Company detection is retired (see build_run_payload_from_extraction).
    # PayrollRun.detected_company_name is deliberately left null rather than
    # echoing the client name into a field it no longer represents.
    detected_company_name = None
    validation = validate_payroll_rows(mapped_rows, client, month, year, detected_company_name)
    validation.setdefault("summary_warnings", []).extend(
        extraction.get("mapping_errors", [])
    )
    import_summary = summarize_import(mapped_rows, validation)
    current_app.logger.info(
        "Smart Excel Import Engine: matched_sheet=%s header_row=%s columns=%s mapping=%s rows=%s ignored=%s warnings=%s",
        matched_sheet_name,
        extraction["detected_header_row"],
        extraction["columns"],
        extraction["mapping"],
        len(mapped_rows),
        extraction["ignored_rows"],
        len(validation["per_row_warnings"]) + len(validation["summary_warnings"]),
    )

    return {
        "mode": "single_client",
        "source_filename": source_filename,
        "matched_sheet_name": matched_sheet_name,
        "detected_header_row": extraction["detected_header_row"],
        "client_company_id": client.id,
        "client_company_name": client.name,
        "month": month,
        "year": year,
        "columns": extraction["columns"],
        "mapping": extraction["mapping"],
        "mapping_errors": extraction.get("mapping_errors", []),
        "unmapped_columns": [column for column, field in extraction["mapping"].items() if field == "unmapped"],
        "preview_rows": extraction["preview_rows"],
        "mapped_rows": mapped_rows,
        "worker_stats": extraction["worker_stats"],
        "status_breakdown": extraction["status_breakdown"],
        "import_summary": import_summary,
        "detected_company_name": detected_company_name,
        "validation": validation,
    }, None


def build_multi_client_payload(file_path, source_filename, month, year):
    # A bureau's workbook is matched only against the bureau's own clients, so a
    # sheet named after someone else's company can never create or replace
    # their run (the gate re-checks every company in the payload on confirm).
    clients = operator_query(ClientCompany).filter_by(status="Active").all()
    candidates = payroll_sheet_candidates(file_path)
    current_app.logger.info(
        "Smart Excel Import Engine multi-client: workbook sheets=%s candidates=%s",
        workbook_sheet_names(file_path),
        candidates,
    )
    if not candidates:
        return None, "No valid payroll rows were found. Please check the selected sheet, header row, or Excel format."

    runs = []
    unmatched_sheets = []
    known_names = [company.name for company in operator_query(ClientCompany).all()]
    for candidate in candidates:
        if is_consolidated_sheet(candidate["sheet_name"]):
            extraction = extract_payroll_sheet(file_path, candidate["sheet_name"])
            if not extraction["mapped_rows"]:
                return None, f"No valid worker rows extracted from sheet '{candidate['sheet_name']}'. Check that the header row contains recognizable payroll column names."

            grouped_rows = {}
            for row in extraction["mapped_rows"]:
                group_name = str(row.get("client_company") or "").strip()
                if group_name:
                    grouped_rows.setdefault(group_name, []).append(row)

            if not grouped_rows:
                unmatched_sheets.append(
                    {
                        "sheet_name": candidate["sheet_name"],
                        "reason": "Consolidated sheet has no Client or Company column.",
                    }
                )
                continue

            for group_name, group_rows in grouped_rows.items():
                client = match_client_for_sheet(group_name, clients)
                if not client:
                    unmatched_sheets.append(
                        {
                            "sheet_name": f"{candidate['sheet_name']} - {group_name}",
                            "reason": "Client group could not be matched.",
                        }
                    )
                    continue
                runs.append(
                    build_run_payload_from_extraction(
                        extraction,
                        group_rows,
                        file_path,
                        source_filename,
                        client,
                        month,
                        year,
                        known_names,
                    )
                )
            continue

        client = match_client_for_sheet(candidate["sheet_name"], clients)
        if not client:
            unmatched_sheets.append(candidate)
            continue
        extraction = extract_payroll_sheet(file_path, candidate["sheet_name"])
        if not extraction["mapped_rows"]:
            return None, f"No valid worker rows extracted from sheet '{candidate['sheet_name']}'. Check that the header row contains recognizable payroll column names."
        runs.append(
            build_run_payload_from_extraction(
                extraction,
                extraction["mapped_rows"],
                file_path,
                source_filename,
                client,
                month,
                year,
                known_names,
            )
        )

    if not runs:
        return None, "No valid matched client payroll rows were found. Please check client sheet names and Excel format."

    return {
        "mode": "multi_client",
        "source_filename": source_filename,
        "month": month,
        "year": year,
        "runs": runs,
        "unmatched_sheets": unmatched_sheets,
    }, None


def handle_payroll_upload(now):
    import_mode = request.form.get("import_mode") or "single_client"
    client_id = request.form.get("client_company_id")
    if import_mode == "single_client" and not client_id:
        flash("Select a client company before uploading payroll.", "warning")
        return redirect(url_for("payroll.new_run"))

    month = request.form.get("month") or now.strftime("%B")
    year = int(request.form.get("year") or now.year)
    file_storage = request.files.get("payroll_file")
    if not file_storage or not file_storage.filename:
        flash("Choose an Excel file to upload.", "warning")
        return redirect(url_for("payroll.new_run"))
    if not allowed_excel_file(file_storage.filename):
        flash("Only .xlsx, .xls, or .csv files are supported.", "warning")
        return redirect(url_for("payroll.new_run"))

    source_filename = file_storage.filename
    try:
        file_path = save_temporary_upload(file_storage)
    except SpreadsheetValidationError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("payroll.new_run"))
    try:
        # Shape Guard: refuse a Raw Hours workbook before any column mapping,
        # preview, or validation runs — otherwise the standard importer chews a
        # raw-hours sheet into scores of invalid rows (the Book1.xlsx case).
        # Only need the raw signal here; a genuine standard/unknown workbook
        # falls through to the existing importer unchanged. The friendly message
        # + "Go to Raw Hour Upload" button render from the wrong_tab flag.
        if looks_like_raw_hours(file_path):
            return redirect(url_for("payroll.new_run", wrong_tab="raw"))
        if import_mode == "multi_client":
            payload, error = build_multi_client_payload(file_path, source_filename, month, year)
            client_for_batch = None
        else:
            client = db.get_or_404(ClientCompany, client_id)
            payload, error = build_single_payload(file_path, source_filename, client, month, year)
            client_for_batch = client
    finally:
        try:
            os.remove(file_path)
        except OSError:
            pass

    if error:
        flash(error, "danger")
        return redirect(url_for("payroll.new_run"))

    batch_client_id = (
        client_for_batch.id
        if client_for_batch
        else payload["runs"][0]["client_company_id"]
    )

    batch = ImportBatch(
        client_company_id=batch_client_id,
        payroll_month=month,
        payroll_year=year,
        uploaded_by=current_user.id,
        original_filename=source_filename,
        import_mode=payload["mode"],
        source_sheet_name=payload.get("matched_sheet_name"),
        status="Previewed",
        total_rows=(payload["import_summary"]["total_rows"] if payload["mode"] == "single_client" else sum(run["import_summary"]["total_rows"] for run in payload["runs"])),
        valid_rows=(payload["import_summary"]["valid_rows"] if payload["mode"] == "single_client" else sum(run["import_summary"]["valid_rows"] for run in payload["runs"])),
        invalid_rows=(payload["import_summary"]["invalid_rows"] if payload["mode"] == "single_client" else sum(run["import_summary"]["invalid_rows"] for run in payload["runs"])),
        total_workers=(payload["worker_stats"]["total_unique_workers"] if payload["mode"] == "single_client" else sum(run["worker_stats"]["total_unique_workers"] for run in payload["runs"])),
        gross_total=(payload["import_summary"]["gross_total"] if payload["mode"] == "single_client" else sum(run["import_summary"]["gross_total"] for run in payload["runs"])),
        net_total=(payload["import_summary"]["net_total"] if payload["mode"] == "single_client" else sum(run["import_summary"]["net_total"] for run in payload["runs"])),
        paye_total=(payload["import_summary"]["paye_total"] if payload["mode"] == "single_client" else sum(run["import_summary"]["paye_total"] for run in payload["runs"])),
        ssnit_total=(payload["import_summary"]["ssnit_total"] if payload["mode"] == "single_client" else sum(run["import_summary"]["ssnit_total"] for run in payload["runs"])),
        validation_summary=(
            "\n".join(payload["validation"]["summary_warnings"])
            if payload["mode"] == "single_client"
            else "\n".join(warning for run in payload["runs"] for warning in run["validation"]["summary_warnings"])
        ),
    )
    db.session.add(batch)
    db.session.flush()
    record_audit("Payroll upload", batch, f"Uploaded {source_filename} for preview.")
    payload["import_batch_id"] = batch.id
    import_id = save_import_session(payload)
    return redirect(url_for("payroll.preview", import_id=import_id))


# The runs list is platform-operator facing and grows with clients x months, so
# it is paginated. 50 keeps every realistic current dataset on one page while
# capping an unbounded .all() as history accumulates.
RUNS_PER_PAGE = 50


# --- Creating a run ----------------------------------------------------------
# Its own page, and its own route (Phase 4, Task 4.2). The upload wizard used to
# sit permanently open ABOVE the runs list, so the most common visit to this
# section — "show me the runs" — opened on a form nobody had asked for, and the
# list, the thing named in the sidebar, started below the fold.
#
# The gate is `can_import_payroll`, not the `role != "admin"` literal that used
# to guard the list route's POST. That literal disagreed with
# PAYROLL_IMPORT_ROLES, which `preview` and `confirm` are decorated with: a
# superuser was authorized to preview and confirm an import, but not to start
# the upload that produces one.


@payroll_bp.route("/runs/template")
@role_required(*PAYROLL_IMPORT_ROLES)
def payroll_template():
    """The standard-upload workbook, so whoever uploads knows the columns read."""
    from app import payroll_template as template

    return send_file(template.build_template(), download_name=template.TEMPLATE_FILENAME,
                     as_attachment=True, mimetype=template.TEMPLATE_MIMETYPE)


@payroll_bp.route("/runs/new", methods=["GET", "POST"])
@role_required(*PAYROLL_IMPORT_ROLES)
def new_run():
    now = datetime.now()
    if request.method == "POST":
        return handle_payroll_upload(now)
    return render_template(
        "payroll_new_run.html",
        clients=operator_query(ClientCompany).filter_by(status="Active")
        .order_by(ClientCompany.name)
        .all(),
        current_month=now.strftime("%B"),
        current_year=now.year,
        wrong_tab=request.args.get("wrong_tab"),
    )


@payroll_bp.route("/runs")
@platform_required
def runs():
    return render_template("payroll_runs.html", **_runs_context())


def _runs_body_response(category, message):
    """Re-render just the runs table body and attach a toast — the answer to an
    in-place approve/reject, so the operator stays on the queue they are working
    through instead of being bounced to the run they just cleared and back.

    Same shape as employees._roster_body_response, deliberately: one partial-swap
    pattern in the codebase, not two."""
    body = render_template("payroll/_runs_body.html", **_runs_context())
    return with_toast(make_response(body), category, message)


def _runs_context():
    selected_client = None
    query = operator_query(PayrollRun)
    client_id = request.args.get("client_id")
    status_filter = request.args.get("status", "")
    if client_id:
        selected_client = db.get_or_404(ClientCompany, client_id)
        query = query.filter(PayrollRun.client_company_id == selected_client.id)
    if status_filter == "needs_approval":
        query = query.filter(PayrollRun.status.in_(APPROVABLE_STATUSES))
    elif status_filter:
        query = query.filter(PayrollRun.status == status_filter)
    # Free-text filter. This used to hide rows in the browser, which silently
    # contradicted the server-side pagination below: a run matching the term but
    # sitting on page 2 simply did not exist as far as the user could tell. It is
    # a query predicate now, so a match is found wherever it lives, and the term
    # rides in the URL so a filtered list can be linked and reloaded.
    search = (request.args.get("q") or "").strip()
    if search:
        like = f"%{search}%"
        query = query.outerjoin(PayrollRun.client_company).filter(
            db.or_(
                PayrollRun.month.ilike(like),
                PayrollRun.status.ilike(like),
                db.cast(PayrollRun.year, db.String).ilike(like),
                ClientCompany.name.ilike(like),
                ClientCompany.company_code.ilike(like),
            )
        )
    page = request.args.get("page", 1, type=int)
    # Eager-load client_company (rendered per row) to avoid an N+1 across the page.
    pagination = (
        query.options(joinedload(PayrollRun.client_company))
        .order_by(PayrollRun.created_at.desc())
        .paginate(page=page, per_page=RUNS_PER_PAGE, error_out=False)
    )
    payroll_runs = pagination.items
    distributed_ids = distributed_run_ids([run.id for run in payroll_runs])
    return {
        "payroll_runs": payroll_runs,
        "pagination": pagination,
        "selected_client": selected_client,
        "status_filter": status_filter,
        "search": search,
        "distributed_ids": distributed_ids,
        # Query args to preserve across page links in the Data Table.
        "table_params": {
            k: v for k, v in (
                ("client_id", selected_client.id if selected_client else None),
                ("status", status_filter or None),
                ("q", search or None),
            ) if v is not None
        },
    }


@payroll_bp.route("/preview/<import_id>")
@role_required(*PAYROLL_IMPORT_ROLES)
def preview(import_id):
    payload = load_import_session(import_id)
    client = None
    unregistered, no_contact = [], []
    blocked_by = []
    if payload.get("mode") != "multi_client":
        client = db.get_or_404(ClientCompany, payload["client_company_id"])
        unregistered, no_contact = crossref_employee_records(
            client.id, payload.get("mapped_rows", [])
        )
        # The same hard-stops confirm enforces, shown before the click, so the
        # page never says rows will import when the upload is going to be refused.
        blocked_by = mapping_conflicts(payload.get("mapping") or {}) + collect_blocking_errors(
            payload.get("mapped_rows", []), payload.get("detected_company_name", "")
        )
    return render_template(
        "payroll_preview.html",
        import_id=import_id,
        payload=payload,
        client=client,
        unregistered=unregistered,
        no_contact=no_contact,
        blocked_by=blocked_by,
    )


@payroll_bp.route("/preview/<import_id>/errors")
@role_required(*PAYROLL_IMPORT_ROLES)
def error_report(import_id):
    payload = load_import_session(import_id)
    file_path = export_import_error_report(payload, current_app.config["EXPORT_FOLDER"])
    return send_file(file_path, as_attachment=True)


@payroll_bp.route("/confirm/<import_id>", methods=["POST"])
@role_required(*PAYROLL_IMPORT_ROLES)
def confirm(import_id):
    payload = load_import_session(import_id)
    if payload.get("mode") == "multi_client":
        return confirm_multi_client_import(import_id, payload)
    if not payload.get("mapped_rows"):
        flash(
            "No valid payroll rows were found. Please check the selected sheet, header row, or Excel format.",
            "danger",
        )
        return redirect(url_for("payroll.runs"))
    client = db.get_or_404(ClientCompany, payload["client_company_id"])
    # Spec §8 hard-stops: a corrupted upload (wrong header row, zero-basic
    # active workers) is refused outright — warn-and-proceed is what let
    # production run 9 persist net > gross rows. Cheap, no DB round trips.
    # Mapping conflicts (one field claimed by several columns, mandatory
    # field unmapped) are recomputed from the stored mapping so payloads
    # persisted before this check existed are covered too.
    blocking = mapping_conflicts(payload.get("mapping") or {}) + collect_blocking_errors(
        payload["mapped_rows"], payload.get("detected_company_name", "")
    )
    if blocking:
        for error in blocking:
            flash(error, "danger")
        flash("Import blocked — no payroll run was created.", "danger")
        return redirect(url_for("payroll.preview", import_id=import_id))
    # Reuse the validation computed at upload time (stored in the payload)
    # instead of re-running the whole row sweep — the rows can't have changed
    # between preview and confirm, and the recompute doubled the confirm
    # request's query load. Recompute only for payloads persisted before
    # validation was stored.
    validation = payload.get("validation") or validate_payroll_rows(
        payload["mapped_rows"],
        client,
        payload["month"],
        payload["year"],
        payload.get("detected_company_name", ""),
    )
    duplicate_exists = has_duplicate_payroll(client.id, payload["month"], payload["year"])
    if duplicate_exists and request.form.get("replace_existing") != "1":
        flash("Duplicate payroll found. Tick confirm replacement before importing this client/month again.", "warning")
        return redirect(url_for("payroll.preview", import_id=import_id))
    if duplicate_exists:
        # "Replace" must actually replace: previously this checkbox only
        # suppressed the warning, leaving two live runs for the same
        # client/month double-counting on the dashboard and in the YTD bonus
        # cap. Hard-delete the old run(s) first, subject to the same
        # restrictions as manual deletion — if the old run doesn't qualify
        # (approved, voucher, sent payslips...), refuse loudly instead of
        # silently importing a duplicate.
        ok, reason = replace_existing_runs(client.id, payload["month"], payload["year"])
        if not ok:
            flash(f"Cannot replace the existing payroll: {reason}.", "danger")
            return redirect(url_for("payroll.preview", import_id=import_id))

    payroll_run = create_payroll_run_from_payload(payload, client, validation, "single_client")
    batch_id = payload.get("import_batch_id")
    if batch_id:
        batch = db.session.get(ImportBatch, batch_id)
        if batch:
            batch.status = "Imported"
            batch.payroll_run_id = payroll_run.id
    record_audit("Payroll import confirmed", payroll_run, f"Created payroll run from {payload['source_filename']}.")
    db.session.commit()

    flash("Company-specific payroll run created in Draft status.", "success")
    return redirect(url_for("payroll.detail", run_id=payroll_run.id))


def confirm_multi_client_import(import_id, payload):
    runs = payload.get("runs", [])
    if not runs:
        flash(
            "No valid payroll rows were found. Please check the selected sheet, header row, or Excel format.",
            "danger",
        )
        return redirect(url_for("payroll.runs"))

    # Same §8 hard-stops as the single-client confirm, checked across every
    # sheet BEFORE anything is created — one corrupted sheet blocks the whole
    # multi-client import rather than leaving a partial batch.
    blocking = []
    for run_payload in runs:
        for error in mapping_conflicts(
            run_payload.get("mapping") or {}
        ) + collect_blocking_errors(
            run_payload["mapped_rows"], run_payload.get("detected_company_name", "")
        ):
            blocking.append(f"{run_payload.get('client_company_name', 'Sheet')}: {error}")
    if blocking:
        for error in blocking:
            flash(error, "danger")
        flash("Import blocked — no payroll runs were created.", "danger")
        return redirect(url_for("payroll.preview", import_id=import_id))

    duplicates = []
    for run_payload in runs:
        if has_duplicate_payroll(run_payload["client_company_id"], run_payload["month"], run_payload["year"]):
            duplicates.append(run_payload)
    if duplicates and request.form.get("replace_existing") != "1":
        duplicate_names = ", ".join(d["client_company_name"] for d in duplicates)
        flash(
            f"Duplicate payroll found for: {duplicate_names}. Tick confirm replacement before importing again.",
            "warning",
        )
        return redirect(url_for("payroll.preview", import_id=import_id))
    for run_payload in duplicates:
        # Replacement means the old run really goes away (see the single-client
        # confirm). Refuse the whole import if any old run isn't deletable.
        ok, reason = replace_existing_runs(
            run_payload["client_company_id"], run_payload["month"], run_payload["year"]
        )
        if not ok:
            db.session.rollback()
            flash(
                f"Cannot replace the existing payroll for {run_payload['client_company_name']}: {reason}.",
                "danger",
            )
            return redirect(url_for("payroll.preview", import_id=import_id))

    created_runs = []
    for run_payload in runs:
        client = db.get_or_404(ClientCompany, run_payload["client_company_id"])
        # Same reuse as the single-client confirm: the per-run validation was
        # computed and stored at upload time.
        validation = run_payload.get("validation") or validate_payroll_rows(
            run_payload["mapped_rows"],
            client,
            run_payload["month"],
            run_payload["year"],
            run_payload.get("detected_company_name", ""),
        )
        payroll_run = create_payroll_run_from_payload(run_payload, client, validation, "multi_client")
        created_runs.append(payroll_run)
        record_audit("Payroll import confirmed", payroll_run, f"Created multi-client payroll run from {run_payload['source_filename']}.")

    batch = db.session.get(ImportBatch, parse_import_id_or_404(import_id))
    batch.status = "Imported"
    if created_runs:
        batch.payroll_run_id = created_runs[0].id
    db.session.commit()
    flash(f"{len(created_runs)} client payroll runs created in Draft status.", "success")
    return redirect(url_for("payroll.runs"))


def create_payroll_run_from_payload(payload, client, validation, import_mode):
    from app.employee_audit import set_change_source

    # A payroll upload creates workers it hasn't seen and overwrites the bank,
    # MoMo and salary details of those it has; the audit rows say so.
    set_change_source(f"payroll upload for {payload['month']} {payload['year']}")
    status_breakdown = payload.get("status_breakdown") or {}
    payroll_run = PayrollRun(
        month=payload["month"],
        year=int(payload["year"]),
        status=DRAFT,
        created_by=current_user.id,
        client_company_id=client.id,
        total_workers=payload["worker_stats"]["total_unique_workers"],
        total_unique_workers=payload["worker_stats"]["total_unique_workers"],
        total_rows_imported=payload["worker_stats"]["total_rows"],
        duplicate_workers_found=payload["worker_stats"]["duplicate_count"],
        source_filename=payload["source_filename"],
        source_sheet_name=payload.get("matched_sheet_name"),
        detected_header_row=payload.get("detected_header_row") or 0,
        import_mode=import_mode,
        import_type="Multi-Sheet Upload" if import_mode == "multi_client" else "Single Company Upload",
        detected_company_name=payload.get("detected_company_name"),
        active_workers=status_breakdown.get("active", 0),
        inactive_workers=status_breakdown.get("inactive", 0),
        terminated_workers=status_breakdown.get("terminated", 0),
        on_leave_workers=status_breakdown.get("on_leave", 0),
        unknown_status_workers=status_breakdown.get("unknown", 0),
        notes="\n".join(validation["summary_warnings"]),
    )
    db.session.add(payroll_run)
    db.session.flush()

    totals = {
        "gross": 0,
        "deductions": 0,
        "net": 0,
        "paye": 0,
        "ssnit": 0,
    }
    # The client's whole roster in ONE query. The previous per-row
    # Employee.query + db.session.flush() pair was 2 round trips per row and
    # a large share of why big confirms hit the worker timeout. New employees
    # created during this import are added to the map so duplicate staff IDs
    # within one file reuse the same record instead of re-querying.
    # Keyed by the NORMALISED staff id ("DCL 9" == "DCL9") so an upload with
    # spacing/case variants resolves to the roster record instead of forking
    # a duplicate Employee.
    employees_by_staff_id = {
        normalise_emp_id(e.staff_id): e
        for e in Employee.query.filter_by(client_company_id=client.id).all()
    }
    for index, row in enumerate(payload["mapped_rows"], start=1):
        if not str(row.get("staff_id") or "").strip() and not str(row.get("full_name") or "").strip():
            continue

        employee = create_or_update_employee_from_import(
            row, client, payroll_run, index, employees_by_staff_id
        )

        warnings = validation["per_row_warnings"].get(str(index)) or validation[
            "per_row_warnings"
        ].get(index, [])
        item = PayrollItem(
            payroll_run_id=payroll_run.id,
            employee=employee,
            staff_id=row.get("staff_id"),
            full_name=row.get("full_name"),
            status=row.get("status"),
            service_line=row.get("service_line"),
            job_role=row.get("job_role"),
            payroll_month=row.get("payroll_month"),
            ssnit_number=row.get("ssnit_number"),
            ghana_card_number=row.get("ghana_card_number"),
            bank_name=row.get("bank_name"),
            bank_branch=row.get("bank_branch"),
            bank_account_number=row.get("bank_account_number"),
            momo_number=row.get("momo_number"),
            email=row.get("email"),
            basic_salary=float(row.get("basic_salary") or 0),
            transport_allowance=float(row.get("transport_allowance") or 0),
            housing_allowance=float(row.get("housing_allowance") or 0),
            medical_allowance=float(row.get("medical_allowance") or 0),
            meal_allowance=float(row.get("meal_allowance") or 0),
            productivity_bonus=float(row.get("productivity_bonus") or 0),
            end_of_year_bonus=float(row.get("end_of_year_bonus") or 0),
            overtime_hours=float(row.get("overtime_hours") or 0),
            overtime_pay=float(row.get("overtime_pay") or 0),
            # Imported overtime is a hand-keyed lump sum (the ACS model);
            # 'computed' is reserved for the raw hours x rate path.
            overtime_source="manual",
            other_allowances=float(row.get("other_allowances") or 0),
            pay_difference=float(row.get("pay_difference") or 0),
            gross_pay=float(row.get("gross_pay") or 0),
            paye=float(row.get("paye") or 0),
            ssnit=float(row.get("ssnit") or 0),
            tier_2_pension=float(row.get("tier_2_pension") or 0),
            pf_fund_employee=float(row.get("pf_fund_employee") or 0),
            pf_fund_employer=float(row.get("pf_fund_employer") or 0),
            loan_deduction=float(row.get("loan_deduction") or 0),
            loan_advance=float(row.get("loan_advance") or 0),
            welfare_deduction=float(row.get("welfare_deduction") or 0),
            iou_deduction=float(row.get("iou_deduction") or 0),
            other_deductions=float(row.get("other_deductions") or 0),
            total_deductions=float(row.get("total_deductions") or 0),
            net_pay=float(row.get("net_pay") or 0),
            validation_status="Warning" if warnings else "OK",
            warning_notes="; ".join(warnings),
        )
        db.session.add(item)
        totals["gross"] += item.gross_pay
        totals["deductions"] += item.total_deductions
        totals["net"] += item.net_pay
        totals["paye"] += item.paye
        totals["ssnit"] += item.ssnit

    payroll_run.total_gross_pay = totals["gross"]
    payroll_run.total_deductions = totals["deductions"]
    payroll_run.total_net_pay = totals["net"]
    payroll_run.total_paye = totals["paye"]
    payroll_run.total_ssnit = totals["ssnit"]

    # Statutory figures are computed the moment the import is confirmed — any
    # SSF/PAYE numbers from the uploaded file are preview-only and never
    # survive as the official values. The manual "Calculate Pay" button stays
    # for recomputing after grid edits.
    auto_calculate_on_confirm(payroll_run)
    return payroll_run


def _calculation_error_text(exc):
    """Why a calculation failed, worded for the person who has to fix it.

    A policy refusal or a missing rate version already says what to do, so its
    own sentence is kept. Anything else is a fault: its exception text belongs in
    the application log, not on a payroll clerk's screen. "|" separates the risk
    gate's reasons, so it cannot appear inside one.
    """
    from app.payroll_calculations.deductions import DeductionPolicyError

    cause = exc.__cause__ if isinstance(exc.__cause__, DeductionPolicyError) else exc
    # Exactly LookupError, which is how a missing rate version is reported: its
    # subclass KeyError is a fault, and carries a field name rather than a reason.
    if cause.args and (isinstance(cause, DeductionPolicyError) or type(cause) is LookupError):
        text = str(cause.args[0])
    else:
        text = "Check the run's figures, then use Calculate pay to try again."
    return text.replace("|", "/")[:400]


def _waiting_for_yearly_limits(payroll_run, statutory_rate):
    from app.yearly_rates import covers

    return not covers(statutory_rate, payroll_run.year)


def _record_calculation_failure(payroll_run, exc):
    """Discard a failed Calculate pay, then keep the reason on the run."""
    db.session.rollback()
    payroll_run.calculation_error = _calculation_error_text(exc)
    db.session.commit()


def auto_calculate_on_confirm(payroll_run):
    """Run the salaried statutory calculation on a freshly confirmed run.

    If no statutory rate version covers the run's period the run is left in
    Draft with the uploaded figures and a visible warning — the import itself
    must not fail, but the numbers are not trustworthy until Calculate Pay
    succeeds."""
    from app.payroll_calculations import statutory_rate_for_run

    db.session.flush()
    try:
        statutory_rate = statutory_rate_for_run(payroll_run)
    except (LookupError, ValueError) as exc:
        payroll_run.calculation_error = _calculation_error_text(exc)
        record_audit(
            "Payroll auto-calculation skipped",
            payroll_run,
            f"Imported figures kept unverified: {exc}",
        )
        flash(
            f"Payroll imported but statutory figures could NOT be computed: {exc}",
            "warning",
        )
        return

    # The math itself (recalculate_salaried_items) used to run unprotected —
    # any exception there (bad row data, an edge case in the calculator)
    # propagated as a raw 500 with zero diagnostic trail: no Postgres error,
    # nothing in the audit log, just "Internal Server Error." Catch broadly
    # here so a bad row degrades the run (kept in Draft, uploaded figures
    # intact, visible warning) instead of taking down the whole request —
    # matching the "import itself must not fail" contract above.
    try:
        recalculate_salaried_items(payroll_run, statutory_rate)
        db.session.flush()
        refresh_run_totals(payroll_run)
    except Exception as exc:
        # No rollback here: the PayrollRun/PayrollItem rows from
        # create_payroll_run_from_payload are already flushed in this same
        # (uncommitted) transaction. A rollback would silently discard the
        # entire import, contradicting "uploaded figures were kept" below.
        # Per-worker results are staged before writes: a policy error retains
        # the uploaded figures for the whole run until the evidence is fixed.
        current_app.logger.exception(
            "auto_calculate_on_confirm: calculation failed for run %s", payroll_run.id
        )
        payroll_run.calculation_error = _calculation_error_text(exc)
        record_audit(
            "Payroll auto-calculation failed",
            payroll_run,
            f"{type(exc).__name__}: {exc}",
        )
        if _waiting_for_yearly_limits(payroll_run, statutory_rate):
            flash(
                f"Payroll imported. Its tax can't be worked out yet, because SSNIT's limits for "
                f"{payroll_run.year} haven't been confirmed in {current_app.config['APP_BRAND_NAME']}. You don't need to upload it "
                "again: it will be worked out once they are.",
                "warning",
            )
            return
        # The exception repr and the hosting provider's name stay out of this
        # message: it is read by a payroll clerk who has no access to logs and
        # nothing to do with either. The traceback is already in the application
        # log (above) and the audit trail carries the type for support to follow up.
        flash(
            "Payroll imported but the statutory calculation failed, so the figures "
            "are not yet verified. Uploaded figures were kept. "
            "Use Calculate Pay to retry — if it keeps "
            "failing, the run's activity trail records what went wrong.",
            "danger",
        )
        return

    payroll_run.calculation_error = None
    record_audit(
        "Payroll auto-calculated on import",
        payroll_run,
        f"Statutory SSF/PAYE computed for {len(payroll_run.items)} workers on "
        f"confirm. Statutory rates effective {statutory_rate.effective_from.isoformat()}.",
    )


def recalculate_salaried_items(payroll_run, statutory_rate):
    """Recompute every item's statutory figures from its raw earnings inputs."""
    from app.payroll_calculations import bonus_concession_used_ytd_bulk
    from app.payroll_calculations.salaried import SalariedCalculator

    calculator = SalariedCalculator(statutory_rate)
    # Annual bonus concession cap, enforced once per tax year: subtract
    # whatever concession each employee's OTHER runs already used. Fetched
    # for the whole run in ONE query — the per-item version was a join query
    # per worker and helped push large confirms past the worker timeout.
    try:
        used_ytd_by_employee = bonus_concession_used_ytd_bulk(
            [item.employee_id for item in payroll_run.items],
            payroll_run.year,
            exclude_run_id=payroll_run.id,
        )
    except Exception as exc:
        raise RuntimeError(
            f"bonus_concession_used_ytd_bulk failed for run {payroll_run.id}: {exc}"
        ) from exc
    # Tax relief comes off the roster record; loading it via item.employee
    # inside the loop would be one lazy-load query per item, so prefetch the
    # run's employees in one query instead.
    employee_ids = [item.employee_id for item in payroll_run.items if item.employee_id]
    # Previous: relief_by_employee = {e.id: (e.tax_relief_monthly or 0) ...}
    roster_by_employee = (
        {
            e.id: e
            for e in Employee.query.options(selectinload(Employee.tax_relief_approvals)).filter(Employee.id.in_(set(employee_ids))).all()
        }
        if employee_ids
        else {}
    )
    calculated_items = []
    for item in payroll_run.items:
        used_ytd = used_ytd_by_employee.get(item.employee_id, 0.0)
        employee = roster_by_employee.get(item.employee_id)
        try:
            result = _calculate_item(calculator, item, used_ytd, employee, payroll_run)
        except Exception as exc:
            raise RuntimeError(
                f"SalariedCalculator.calculate failed for staff_id={item.staff_id!r} "
                f"(item id={item.id}, employee_id={item.employee_id}): {exc}"
            ) from exc
        calculated_items.append((item, result))
    # Previous code wrote each result before calculating the next worker.
    # A missing approval on a later row must not leave half the run updated.
    for item, result in calculated_items:
        for field, value in result.as_payroll_item_fields().items():
            setattr(item, field, value)
        _merge_calculation_warnings(item, getattr(result, "warnings", []))
        apply_overtime_concession_warning(item, statutory_rate)
    verify_statutory_invariants(payroll_run, statutory_rate)


# Substring marker that identifies OUR junior-staff note inside warning_notes,
# so recalculation can replace a stale copy instead of stacking duplicates.
_JUNIOR_OT_MARKER = "junior-staff qualifying threshold"


def _merge_calculation_warnings(item, warnings):
    policy_notes = (
        "Employee provident fund remains", "Provident-fund cash deduction exceeds",
        "Tax relief not applied:", "Overtime included in ordinary PAYE:",
        "Overtime is included in ordinary taxable income",
        "no tax deduction applied because an approved scheme/reference is missing.",
        "only the allowable amount reduces chargeable income.",
        "Pension component rounding needs reconciliation:",
    )
    notes = [note.strip() for note in (item.warning_notes or "").split(";") if note.strip() and not note.strip().startswith(policy_notes)]
    notes.extend(note for note in warnings if note and note not in notes)
    item.warning_notes = "; ".join(notes)
    if notes:
        item.validation_status = "Warning"


def apply_overtime_concession_warning(item, statutory_rate):
    """Describe the applied treatment; retain warning-only behavior for old runs."""
    existing = [
        note.strip()
        for note in (item.warning_notes or "").split(";")
        if note.strip() and _JUNIOR_OT_MARKER not in note
    ]
    threshold = float(statutory_rate.overtime_junior_monthly_threshold or 0)
    if getattr(statutory_rate, "deductions_policy_version", 0):
        # Previous policy merely warned while applying the concession to everyone.
        if (item.overtime_ordinary_pay or 0) > 0 and not any(note.startswith("Overtime included in ordinary PAYE:") for note in existing):
            existing.append("Overtime is included in ordinary taxable income because concession eligibility was not established.")
        item.warning_notes = "; ".join(dict.fromkeys(existing))
        if existing:
            item.validation_status = "Warning"
        elif item.validation_status == "Warning":
            item.validation_status = "OK"
        return
    if (
        threshold > 0
        and float(item.overtime_pay or 0) > 0
        and float(item.basic_salary or 0) > threshold
    ):
        existing.append(
            "Overtime taxed at the concessionary flat rates, but basic salary "
            f"(GHS {item.basic_salary:,.2f}) is above the GRA "
            f"{_JUNIOR_OT_MARKER} (GHS {threshold:,.2f}/month) — strictly, "
            "this worker's overtime belongs in the marginal PAYE bands."
        )
    item.warning_notes = "; ".join(existing)
    if existing:
        item.validation_status = "Warning"
    elif item.validation_status == "Warning":
        item.validation_status = "OK"


def verify_statutory_invariants(payroll_run, statutory_rate):
    """Spec §8 hard-stops on DERIVED figures. Since net pay and SSNIT are
    computed, a violation can only mean a compute or import-mapping bug — the
    kind that shipped net > gross in production run 9. Raise loudly instead of
    persisting a bad run; callers keep the run in Draft with the failure
    visible."""
    from app.money import D, money

    problems = []
    for item in payroll_run.items:
        gross = float(item.gross_pay or 0)
        net = float(item.net_pay or 0)
        advance = float(item.loan_advance or 0)
        who = item.staff_id or item.full_name or f"item {item.id}"
        # Net can legitimately exceed gross only by the cash advance.
        if net > gross + advance + 0.01:
            problems.append(f"{who}: net {net:.2f} exceeds gross {gross:.2f}")
        # Previous: expected_ssnit = money(D(item.basic_salary or 0) * D(statutory_rate.ssf_employee_rate))
        pension_base = (item.pensionable_salary or 0) if getattr(statutory_rate, "deductions_policy_version", 0) else (item.basic_salary or 0)
        expected_ssnit = money(D(pension_base) * D(statutory_rate.ssf_employee_rate))
        if abs(float(item.ssnit or 0) - expected_ssnit) > 0.01:
            problems.append(
                f"{who}: SSNIT {float(item.ssnit or 0):.2f} != "
                f"{expected_ssnit:.2f} (basic x {statutory_rate.ssf_employee_rate})"
            )
    if problems:
        shown = "; ".join(problems[:5])
        more = f" (+{len(problems) - 5} more)" if len(problems) > 5 else ""
        raise RuntimeError(f"Statutory invariant violation: {shown}{more}")


def _calculate_item(calculator, item, used_ytd, employee, payroll_run):
    from app.payroll_calculations import period_start
    from app.payroll_calculations.deductions import context_for_employee

    return calculator.calculate(
            item.basic_salary,
            transport_allowance=item.transport_allowance,
            housing_allowance=item.housing_allowance,
            medical_allowance=item.medical_allowance,
            meal_allowance=item.meal_allowance,
            productivity_bonus=item.productivity_bonus,
            end_of_year_bonus=item.end_of_year_bonus,
            other_allowances=item.other_allowances,
            overtime_pay=item.overtime_pay,
            pay_difference=item.pay_difference,
            pf_fund_employee=item.pf_fund_employee,
            pf_fund_employer=item.pf_fund_employer or 0,
            # Previous: tax_relief_monthly=tax_relief_monthly (undated roster amount).
            tax_relief_monthly=(employee.tax_relief_monthly or 0) if employee else 0,
            calculation_context=context_for_employee(employee, period_start(payroll_run.month, payroll_run.year)),
            loan_deduction=item.loan_deduction,
            loan_advance=item.loan_advance,
            welfare_deduction=item.welfare_deduction,
            iou_deduction=item.iou_deduction,
            other_deductions=item.other_deductions,
            bonus_concession_used_ytd=used_ytd,
        )


def refresh_run_totals(payroll_run):
    """Re-derive the run's persisted totals from its items."""
    items = PayrollItem.query.filter_by(payroll_run_id=payroll_run.id).all()
    payroll_run.total_gross_pay = round(sum(i.gross_pay or 0 for i in items), 2)
    payroll_run.total_deductions = round(sum(i.total_deductions or 0 for i in items), 2)
    payroll_run.total_net_pay = round(sum(i.net_pay or 0 for i in items), 2)
    payroll_run.total_paye = round(sum(i.paye or 0 for i in items), 2)
    payroll_run.total_ssnit = round(sum(i.ssnit or 0 for i in items), 2)
    payroll_run.total_ssnit_employer = round(
        sum(i.ssf_employer or 0 for i in items), 2
    )
    payroll_run.total_workers = len(items)


def create_or_update_employee_from_import(
    row, client, payroll_run, row_index, employees_by_staff_id
):
    """``employees_by_staff_id`` is the client's prefetched roster keyed by
    NORMALISED staff id ({normalise_emp_id(staff_id): Employee}); newly
    created employees are inserted into it so later rows (and later imports
    in the same request) reuse them without another query."""
    # Normalise the join key exactly like the roster side
    # (Employee.normalise_staff_id): "DCL 9" -> "DCL9". Without this, an
    # upload with a spacing variant created a second Employee for the same
    # worker, splitting their history and breaking payslip distribution's
    # contact lookup (which normalises before matching).
    staff_id = normalise_emp_id(row.get("staff_id") or "")
    full_name = str(row.get("full_name") or "").strip()
    if not staff_id:
        staff_id = f"IMPORT-{client.id}-{payroll_run.id}-{row_index}"
    if not full_name:
        full_name = f"Imported Worker {staff_id}"

    employee = employees_by_staff_id.get(staff_id)
    if employee is None:
        employee = Employee(
            staff_id=staff_id,
            client_company_id=client.id,
            status="Active",
            employment_type="Imported Payroll Worker",
            service_line="Personnel Outsourcing",
        )
        db.session.add(employee)
        employees_by_staff_id[staff_id] = employee

    employee.full_name = full_name
    employee.ssnit_number = row.get("ssnit_number") or employee.ssnit_number
    employee.ghana_card_number = row.get("ghana_card_number") or employee.ghana_card_number
    employee.bank_name = row.get("bank_name") or employee.bank_name
    employee.bank_branch = row.get("bank_branch") or employee.bank_branch
    employee.bank_account_number = row.get("bank_account_number") or employee.bank_account_number
    employee.momo_number = row.get("momo_number") or employee.momo_number
    employee.email = row.get("email") or employee.email
    employee.status = row.get("status") or employee.status
    employee.service_line = row.get("service_line") or employee.service_line
    employee.basic_salary = float(row.get("basic_salary") or employee.basic_salary or 0)
    employee.assigned_client = client.name
    return employee


# How many payroll rows the detail page renders at once. The grid used to render
# the whole run, so a 400-worker payroll built a 400-row table on every view of
# the page — including views whose only purpose was to click Approve.
ITEMS_PER_PAGE = 50


def _run_actions(run, role, distributed, recommended):
    """The run's lifecycle controls, ranked, for ``macros/ui.html::action_bar``.

    Two independent questions are intersected here and nowhere else: *what does
    this run need next* (``recommended_action_for``, role-blind) and *what may
    this person do* (the ``can_*`` predicates, run-state-aware). Exactly one
    control comes back marked ``primary`` — the recommended one, when the role
    is allowed to take it — and the long tail of exports and the delete go to
    ``overflow`` so the bar states a decision instead of a menu.
    """
    recommended_key = recommended["key"] if recommended else None
    actions = []

    def add(key, label, href, method=None, **extra):
        actions.append({
            "label": label,
            "href": href,
            "method": method,
            "primary": key is not None and key == recommended_key,
            **extra,
        })

    if run.status in RISK_GATED_STATUSES:
        add(ACTION_AWAIT_RISK, "Run risk check",
            url_for("oversight.risk_check", run_id=run.id), "POST")
    if run.status == HELD:
        add(ACTION_REVIEW_HOLD, "Release hold",
            url_for("oversight.release_hold", run_id=run.id), "POST")
    if can_calculate_run(role, run):
        add(ACTION_CALCULATE, "Calculate pay",
            url_for("payroll.calculate", run_id=run.id), "POST")
    if can_submit_run_for_approval(role, run):
        add(ACTION_SUBMIT, "Submit for approval",
            url_for("payroll.submit_for_approval", run_id=run.id), "POST")
    if can_approve_run(role, run):
        warning = {}
        if run.calculation_error:
            warning = {
                "danger": True,
                "confirm": "Tax could not be worked out for this run, so it shows the "
                           f"uploaded figures. {run.calculation_error} "
                           "Approve only if you have checked PAYE and SSNIT yourself.",
                "confirm_title": "Approve the uploaded figures",
                "confirm_ok": "Approve anyway",
            }
        add(ACTION_APPROVE, "Approve payroll",
            url_for("payroll.approve", run_id=run.id), "POST", **warning)
    if can_reject_run(role, run):
        add(None, "Reject payroll", url_for("payroll.reject", run_id=run.id), "POST",
            danger=True,
            confirm=f"Reject the {run.month} {run.year} payroll run? "
                    "It goes back to the preparer and cannot be approved until resubmitted.",
            confirm_title="Reject this payroll run", confirm_ok="Reject run")
    if can_mark_run_processed(role, run):
        add(ACTION_MARK_PROCESSED, "Mark processed",
            url_for("payroll.mark_paid", run_id=run.id), "POST")
    if can_distribute_run(role, run):
        add(ACTION_DISTRIBUTE, "Distribute payslips",
            url_for("distribution.run_status", run_id=run.id))
    if can_edit_run_figures(role):
        add(None, "Edit figures", url_for("payroll.edit_items", run_id=run.id))
    if can_manage_wage_rates(role) and run.upload_type == "raw" and run.client_company:
        add(None, "Wage rates",
            url_for("payroll.wage_rates", client_id=run.client_company_id),
            overflow=True)

    # Exports are never the decision — they are what you do once it is made, and
    # they now have a page of their own (Phase 5, Task 5.3). Four identical
    # buttons in this bar told nobody which file they wanted; the Reports page
    # groups them by purpose, previews each, and says why one is unavailable.
    if can_operate_payroll(role):
        add(None, "Reports & exports",
            url_for("payroll.run_reports", run_id=run.id), overflow=True)
    if can_delete_run(role, run):
        company = run.client_company.name if run.client_company else ""
        add(None, "Delete run", url_for("payroll.delete_run", run_id=run.id), "POST",
            danger=True, overflow=True,
            confirm=f"Permanently delete the {company} {run.month} {run.year} payroll run "
                    f"and all {run.total_workers or 0} worker rows? There is no undo and no "
                    "recycle bin — only an audit log entry remains. Type the period to confirm.",
            confirm_title="Delete this payroll run", confirm_ok="Delete run",
            confirm_typed=f"{run.month} {run.year}")

    return actions


@payroll_bp.route("/runs/<int:run_id>")
@platform_required
def detail(run_id):
    payroll_run = db.get_or_404(PayrollRun, run_id)

    # The delete button (and every other lifecycle action) is gated by the
    # can_*_run predicates in app/permissions.py — the ranked bar is assembled in
    # _run_actions above, so the predicate and the delete route share
    # DELETABLE_STATUSES and can't drift apart.
    from app.events import run_activity
    from app.risk import build_recommendations, compare_to_previous, evaluate_run, find_possible_duplicates

    run_distributed = payroll_run.id in distributed_run_ids([payroll_run.id])
    comparison = compare_to_previous(payroll_run)
    duplicates = find_possible_duplicates(payroll_run)
    risk_verdict = evaluate_run(payroll_run)
    role = getattr(current_user, "role", None)
    recommended = recommended_action_for(payroll_run, distributed=run_distributed)

    # The grid is a page of rows, not the run. Ordered explicitly because a
    # paginated query with no ORDER BY may return the same row on two pages.
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    items = (
        PayrollItem.query.filter_by(payroll_run_id=payroll_run.id)
        .order_by(PayrollItem.full_name.asc(), PayrollItem.id.asc())
        .paginate(page=page, per_page=ITEMS_PER_PAGE, error_out=False)
    )

    return render_template(
        "payroll_detail.html",
        payroll_run=payroll_run,
        activity=run_activity(payroll_run),
        run_distributed=run_distributed,
        comparison=comparison,
        duplicates=duplicates,
        risk_verdict=risk_verdict,
        recommendations=build_recommendations(payroll_run, risk_verdict, comparison, duplicates),
        recommended=recommended,
        actions=_run_actions(payroll_run, role, run_distributed, recommended),
        items=items,
    )


@payroll_bp.route("/runs/<int:run_id>/calculate", methods=["POST"])
@role_required(*CALCULATE_ROLES)
def calculate(run_id):
    """Compute statutory pay for a run in code — no rep ever types a tax or
    SSF figure. Dispatches on upload_type: 'raw' builds PayrollItems from the
    imported hours × WageRateProfile rates; otherwise each existing item's
    SSNIT/PAYE/net is recomputed from its earnings columns. Uses the
    StatutoryRate version in force for the run's period."""
    from app.payroll_calculations import statutory_rate_for_run
    from app.payroll_calculations.hourly import HourlyShiftCalculator

    payroll_run = db.get_or_404(PayrollRun, run_id)
    if payroll_run.status not in PENDING_STATUSES:
        flash("Only Draft or Pending Approval runs can be recalculated.", "warning")
        return redirect(url_for("payroll.detail", run_id=run_id))
    try:
        statutory_rate = statutory_rate_for_run(payroll_run)
    except (LookupError, ValueError) as exc:
        _record_calculation_failure(payroll_run, exc)
        flash(str(exc), "danger")
        return redirect(url_for("payroll.detail", run_id=run_id))

    if payroll_run.upload_type == "raw":
        # Raw Engine seed/thin runs compute and store their PayrollItems at
        # confirm and never write RawPayEntry hours. The legacy hours-first
        # rebuild below deletes every item and recreates them from RawPayEntry;
        # for an Engine run that set is empty, so it would wipe the payroll to
        # nothing. Only take the destructive rebuild when there
        # are actually raw-hours entries to rebuild from; otherwise the pay is
        # already computed — treat Calculate Pay as a safe no-op.
        if RawPayEntry.query.filter_by(payroll_run_id=payroll_run.id).count() == 0:
            flash(
                "This raw payroll was already computed when it was confirmed — "
                "nothing to recalculate. To change it, re-upload the workbook "
                "(a rich re-seed, or a corrected monthly file).",
                "info",
            )
            return redirect(url_for("payroll.detail", run_id=run_id))
        calculator = HourlyShiftCalculator(payroll_run, statutory_rate)
        try:
            results = calculator.calculate_run()
        except ValueError as exc:
            _record_calculation_failure(payroll_run, exc)
            flash(f"Calculation blocked: {exc}", "danger")
            return redirect(url_for("payroll.detail", run_id=run_id))
        missing = sorted(
            {code for r in results.values() for code in r.missing_rate_codes}
        )
        if missing:
            flash(
                "No wage rate configured for pay code(s): "
                f"{', '.join(missing)}. Add them under Wage Rates, then recalculate.",
                "danger",
            )
            return redirect(url_for("payroll.detail", run_id=run_id))

        PayrollItem.query.filter_by(payroll_run_id=payroll_run.id).delete()
        employees_by_id = {
            e.id: e
            for e in Employee.query.filter_by(
                client_company_id=payroll_run.client_company_id
            ).all()
        }
        for emp_key, result in results.items():
            employee = employees_by_id.get(result.employee_id)
            item = PayrollItem(
                payroll_run_id=payroll_run.id,
                employee_id=result.employee_id,
                staff_id=emp_key,
                full_name=employee.full_name if employee else emp_key,
                status=employee.status if employee else None,
                ssnit_number=employee.ssnit_number if employee else None,
                ghana_card_number=employee.ghana_card_number if employee else None,
                bank_name=employee.bank_name if employee else None,
                bank_branch=employee.bank_branch if employee else None,
                bank_account_number=employee.bank_account_number if employee else None,
                momo_number=employee.momo_number if employee else None,
                email=employee.email if employee else None,
                payroll_month=f"{payroll_run.month} {payroll_run.year}",
                # Raw-hours overtime IS hours x rate — the computed path
                # of the hybrid overtime model.
                overtime_source="computed",
                validation_status="OK" if result.employee_id else "Warning",
                warning_notes=(
                    "" if result.employee_id else "No matching roster employee."
                ),
                **result.as_payroll_item_fields(),
            )
            _merge_calculation_warnings(item, getattr(result, "warnings", []))
            apply_overtime_concession_warning(item, statutory_rate)
            db.session.add(item)
        summary = f"Calculated {len(results)} workers from imported hours."
    else:
        try:
            recalculate_salaried_items(payroll_run, statutory_rate)
        except RuntimeError as exc:
            # Invariant violation (§8 hard-stop) or a row the calculator
            # rejected: keep the stored figures untouched and surface the
            # reason instead of a 500.
            _record_calculation_failure(payroll_run, exc)
            flash(f"Calculation blocked: {exc}", "danger")
            return redirect(url_for("payroll.detail", run_id=run_id))
        summary = f"Recalculated statutory pay for {len(payroll_run.items)} workers."

    payroll_run.calculation_error = None
    db.session.flush()
    refresh_run_totals(payroll_run)

    record_audit(
        "Payroll calculated",
        payroll_run,
        f"{summary} Statutory rates effective {statutory_rate.effective_from.isoformat()}.",
    )
    db.session.commit()
    flash(summary, "success")
    return redirect(url_for("payroll.detail", run_id=run_id))


# Raw-input fields a rep may edit in the grid. Computed figures (gross_pay,
# paye, ssnit, total_deductions, net_pay) are NEVER writable here — they only
# ever come from the calculator, so the grid cannot bypass the statutory math.
EDITABLE_ITEM_FIELDS = (
    "basic_salary",
    "transport_allowance",
    "medical_allowance",
    "meal_allowance",
    "productivity_bonus",
    "end_of_year_bonus",
    "overtime_pay",
    "pay_difference",
    "pf_fund_employee",
    "pf_fund_employer",
    "loan_deduction",
    "loan_advance",
    "welfare_deduction",
    "iou_deduction",
    "other_deductions",
)


@payroll_bp.route("/runs/<int:run_id>/items/edit", methods=["GET", "POST"])
@role_required(*EDIT_FIGURES_ROLES)
def edit_items(run_id):
    """Grid editing of a run's raw input figures without a full re-upload.

    Editable only while the run is Draft — read-only afterwards, so the
    approval flow cannot be bypassed through a back door. Saving does NOT
    recalculate: 'Calculate Pay' stays a separate, separately-audited action
    tied to the statutory rate version, and a rep can batch several cell
    corrections before recomputing once. Every changed field is audit-logged
    with its old and new value.
    """
    payroll_run = db.get_or_404(PayrollRun, run_id)
    editable = payroll_run.status == DRAFT
    is_raw = payroll_run.upload_type == "raw"

    if request.method == "POST":
        if not editable:
            flash("This run is no longer in Draft — figures are read-only.", "warning")
            return redirect(url_for("payroll.edit_items", run_id=run_id))

        changes = 0
        rejected = 0
        if is_raw:
            entries = RawPayEntry.query.filter_by(payroll_run_id=run_id).all()
            for entry in entries:
                raw_value = request.form.get(f"entry-{entry.id}-hours")
                if raw_value is None or not str(raw_value).strip():
                    continue
                try:
                    new_value = float(raw_value)
                except ValueError:
                    rejected += 1
                    continue
                if not math.isfinite(new_value) or new_value < 0:
                    rejected += 1
                    continue
                old_value = float(entry.hours or 0)
                if abs(new_value - old_value) < 0.005:
                    continue
                entry.hours = new_value
                record_audit(
                    "Payroll figures edited",
                    payroll_run,
                    f"Raw hours {entry.employee_id_str}/{entry.pay_code}: "
                    f"{old_value:g} -> {new_value:g}",
                )
                changes += 1
        else:
            for item in payroll_run.items:
                for field in EDITABLE_ITEM_FIELDS:
                    raw_value = request.form.get(f"item-{item.id}-{field}")
                    if raw_value is None or not str(raw_value).strip():
                        continue
                    try:
                        new_value = float(raw_value)
                    except ValueError:
                        rejected += 1
                        continue
                    if not math.isfinite(new_value) or new_value < 0:
                        rejected += 1
                        continue
                    old_value = float(getattr(item, field) or 0)
                    if abs(new_value - old_value) < 0.005:
                        continue
                    setattr(item, field, new_value)
                    record_audit(
                        "Payroll figures edited",
                        payroll_run,
                        f"{item.staff_id or item.full_name} {field}: "
                        f"{old_value:.2f} -> {new_value:.2f}",
                    )
                    changes += 1

                # bank_branch is free text, not a money field — handled outside
                # the numeric loop so the float() guard doesn't reject it.
                raw_branch = request.form.get(f"item-{item.id}-bank_branch")
                if raw_branch is not None:
                    new_branch = raw_branch.strip() or None
                    old_branch = item.bank_branch or None
                    if new_branch != old_branch:
                        item.bank_branch = new_branch
                        record_audit(
                            "Payroll figures edited",
                            payroll_run,
                            f"{item.staff_id or item.full_name} bank_branch: "
                            f"{old_branch or '—'} -> {new_branch or '—'}",
                        )
                        changes += 1
        db.session.commit()
        if rejected:
            flash(f"{rejected} invalid value(s) were ignored (must be numbers >= 0).", "warning")
        if changes:
            flash(
                f"Saved {changes} change(s). Computed figures are now stale — "
                "run Calculate Pay to recompute PAYE/SSNIT/net.",
                "success",
            )
        else:
            flash("No changes to save.", "info")
        return redirect(url_for("payroll.edit_items", run_id=run_id))

    raw_entries = (
        RawPayEntry.query.filter_by(payroll_run_id=run_id)
        .order_by(RawPayEntry.employee_id_str, RawPayEntry.pay_code)
        .all()
        if is_raw
        else []
    )
    return render_template(
        "payroll_items_edit.html",
        payroll_run=payroll_run,
        editable=editable,
        is_raw=is_raw,
        raw_entries=raw_entries,
        editable_fields=EDITABLE_ITEM_FIELDS,
    )


@payroll_bp.route("/clients/<int:client_id>/wage-rates", methods=["GET", "POST"])
@role_required(*WAGE_RATE_ROLES)
def wage_rates(client_id):
    """Admin-managed hourly rates per pay code for a raw/hourly client —
    client-wide defaults plus optional per-employee overrides."""
    client = db.get_or_404(ClientCompany, client_id)
    if request.method == "POST":
        pay_code = (request.form.get("pay_code") or "").strip().upper()
        try:
            hourly_rate = float(request.form["hourly_rate"])
        except (KeyError, ValueError):
            flash("Enter a numeric hourly rate.", "warning")
            return redirect(url_for("payroll.wage_rates", client_id=client_id))
        if not pay_code or hourly_rate <= 0:
            flash("Pay code and a positive hourly rate are required.", "warning")
            return redirect(url_for("payroll.wage_rates", client_id=client_id))
        category = (request.form.get("category") or "").strip().lower()
        if category not in WageRateProfile.CATEGORIES:
            flash("Choose a pay category (basic / overtime / bonus / allowance).", "warning")
            return redirect(url_for("payroll.wage_rates", client_id=client_id))
        employee_id = request.form.get("employee_id") or None
        profile = WageRateProfile.query.filter_by(
            client_company_id=client.id,
            employee_id=int(employee_id) if employee_id else None,
            pay_code=pay_code,
        ).first()
        if profile is None:
            profile = WageRateProfile(
                client_company_id=client.id,
                employee_id=int(employee_id) if employee_id else None,
                pay_code=pay_code,
            )
            db.session.add(profile)
        profile.hourly_rate = hourly_rate
        profile.category = category
        profile.description = request.form.get("description") or profile.description
        record_audit(
            "Wage rate saved",
            profile,
            f"{client.name} {pay_code} = {hourly_rate} [{category}] "
            f"({'employee override' if employee_id else 'client default'})",
        )
        db.session.commit()
        flash(f"Rate saved for {pay_code}.", "success")
        return redirect(url_for("payroll.wage_rates", client_id=client_id))

    profiles = (
        WageRateProfile.query.filter_by(client_company_id=client.id)
        .order_by(WageRateProfile.pay_code, WageRateProfile.employee_id)
        .all()
    )
    employees = (
        Employee.query.filter_by(client_company_id=client.id, status="Active")
        .order_by(Employee.staff_id)
        .all()
    )
    # Pay codes seen in this client's raw imports but with no configured rate.
    imported_codes = {
        row[0]
        for row in db.session.query(RawPayEntry.pay_code)
        .join(PayrollRun, RawPayEntry.payroll_run_id == PayrollRun.id)
        .filter(PayrollRun.client_company_id == client.id)
        .distinct()
        .all()
    }
    configured_codes = {p.pay_code for p in profiles if p.employee_id is None}
    missing_codes = sorted(imported_codes - configured_codes)
    return render_template(
        "wage_rates.html",
        client=client,
        profiles=profiles,
        employees=employees,
        missing_codes=missing_codes,
    )


# Single-stage approval: Draft -> Pending Approval -> Approved/Rejected.
# The legacy two-stage review flow (mark-reviewed / submit-review /
# submit-md-approval writing reviewed_by/reviewed_at) is retired; the columns
# remain in the schema but are no longer written.
@payroll_bp.route("/runs/<int:run_id>/submit-for-approval", methods=["POST"])
@role_required(*SUBMIT_APPROVAL_ROLES)
def submit_for_approval(run_id):
    payroll_run = db.get_or_404(PayrollRun, run_id)
    payroll_run.status = PENDING_APPROVAL
    record_audit("Payroll edit", payroll_run, "Payroll moved to Pending Approval.")
    db.session.commit()
    flash("Payroll submitted for approval.", "success")
    return redirect(url_for("payroll.detail", run_id=run_id))


def _approve_run(payroll_run):
    """Mutate ``payroll_run`` into Approved + record the audit entry. Does not
    commit — the caller owns the transaction, so a single-run approval and a
    bulk approval both commit exactly once regardless of how many runs moved."""
    payroll_run.status = APPROVED
    payroll_run.approved_by = current_user.id
    payroll_run.approved_at = datetime.now(timezone.utc)
    record_audit("Payroll approval", payroll_run, "Payroll approved (single-stage approval).")


def _reject_run(payroll_run, notes=None):
    """Mutate ``payroll_run`` into Rejected + record the audit entry. Does not
    commit; see :func:`_approve_run`."""
    payroll_run.status = REJECTED
    payroll_run.rejected_at = datetime.now(timezone.utc)
    payroll_run.notes = notes or payroll_run.notes
    record_audit("Payroll rejection", payroll_run, payroll_run.notes or "Payroll rejected.")


@payroll_bp.route("/runs/<int:run_id>/approve", methods=["POST"])
@role_required(*APPROVAL_ROLES)
def approve(run_id):
    payroll_run = db.get_or_404(PayrollRun, run_id)
    _approve_run(payroll_run)
    db.session.commit()
    message = f"{payroll_run.month} {payroll_run.year} payroll approved."
    # Approving from the queue swaps the row in place; approving from the run's
    # own page still lands on the run. Same route, same mutation, same audit
    # entry — only the reply differs.
    if wants_htmx():
        return _runs_body_response("success", message)
    flash(message, "success")
    return redirect(url_for("payroll.detail", run_id=run_id))


@payroll_bp.route("/runs/<int:run_id>/reject", methods=["POST"])
@role_required(*APPROVAL_ROLES)
def reject(run_id):
    payroll_run = db.get_or_404(PayrollRun, run_id)
    _reject_run(payroll_run, request.form.get("notes"))
    db.session.commit()
    message = f"{payroll_run.month} {payroll_run.year} payroll rejected."
    if wants_htmx():
        return _runs_body_response("warning", message)
    flash(message, "warning")
    return redirect(url_for("payroll.detail", run_id=run_id))


# --- Bulk actions (Phase 2) --------------------------------------------------
# Bulk approve/reject/distribute apply the SAME per-run predicate
# (can_approve_run / can_reject_run / can_distribute_run) and the SAME mutation
# helpers (_approve_run / _reject_run / distribute_run) that back the
# single-run routes above — a bulk action can never do anything to a run that
# clicking its own button one at a time wouldn't have allowed. A run that
# fails the predicate is skipped and reported, never silently dropped or
# forced through.


def _bulk_apply(run_ids, predicate, action, verb):
    """Apply ``action(run)`` to every run in ``run_ids`` that passes
    ``predicate(current_user.role, run)``. Duplicate/invalid ids are ignored.

    Returns ``(done, skipped)`` where ``done`` is a list of
    ``(run, action_result)`` pairs and ``skipped`` is a list of human-readable
    reasons (missing run, or ineligible in its current status)."""
    done, skipped, seen = [], [], set()
    # Normalise + dedupe the ids first (preserving order), then fetch every run in
    # ONE query — previously this was a db.session.get() per id (an N+1). The
    # client_company is eager-loaded because the skip-reason label reads it.
    ordered_ids = []
    for raw_id in run_ids:
        try:
            run_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if run_id in seen:
            continue
        seen.add(run_id)
        ordered_ids.append(run_id)

    runs_by_id = {}
    if ordered_ids:
        rows = (
            PayrollRun.query.options(joinedload(PayrollRun.client_company))
            .filter(PayrollRun.id.in_(ordered_ids))
            .all()
        )
        runs_by_id = {run.id: run for run in rows}

    for run_id in ordered_ids:
        run = runs_by_id.get(run_id)
        if run is None:
            skipped.append(f"Run #{run_id}: not found")
            continue
        if not predicate(current_user.role, run):
            label = f"{run.month} {run.year}"
            if run.client_company:
                label += f" ({run.client_company.name})"
            skipped.append(f"{label}: not eligible to {verb} in its current state ({run.status})")
            continue
        done.append((run, action(run)))
    return done, skipped


def _can_quick_approve(role, run):
    """Approvable from a list. A run showing uploaded figures because its tax
    could not be worked out has to be approved on its own page, where the reason
    is on screen."""
    return can_approve_run(role, run) and not run.calculation_error


def _bulk_redirect_target():
    """Send the operator back to the same filtered runs list they bulk-acted
    from, preserving the client/status filter carried as hidden form fields."""
    return url_for(
        "payroll.runs",
        status=request.form.get("status") or None,
        client_id=request.form.get("client_id") or None,
    )


# Imperative verb (used in the per-run skip reason built by _bulk_apply) ->
# past tense (used in the summary flash below). Spelled out rather than
# suffixed, since "reject" -> "rejected" isn't a plain "+d".
_PAST_TENSE = {"approve": "approved", "reject": "rejected", "distribute": "distributed"}


def _flash_skipped(skipped, verb):
    if not skipped:
        return
    shown = "; ".join(skipped[:8])
    more = f" (+{len(skipped) - 8} more)" if len(skipped) > 8 else ""
    flash(
        f"{len(skipped)} run(s) could not be {_PAST_TENSE[verb]} — {shown}{more}",
        "warning",
    )


@payroll_bp.route("/runs/bulk/approve", methods=["POST"])
@role_required(*APPROVAL_ROLES)
def bulk_approve():
    done, skipped = _bulk_apply(
        request.form.getlist("run_ids"), _can_quick_approve, _approve_run, "approve"
    )
    db.session.commit()
    if done:
        flash(f"Bulk approve: {len(done)} run(s) approved.", "success")
    elif not skipped:
        flash("No runs selected for bulk approve.", "warning")
    _flash_skipped(skipped, "approve")
    return redirect(_bulk_redirect_target())


@payroll_bp.route("/runs/bulk/reject", methods=["POST"])
@role_required(*APPROVAL_ROLES)
def bulk_reject():
    notes = request.form.get("notes")
    done, skipped = _bulk_apply(
        request.form.getlist("run_ids"),
        can_reject_run,
        lambda run: _reject_run(run, notes),
        "reject",
    )
    db.session.commit()
    if done:
        flash(f"Bulk reject: {len(done)} run(s) rejected.", "warning")
    elif not skipped:
        flash("No runs selected for bulk reject.", "warning")
    _flash_skipped(skipped, "reject")
    return redirect(_bulk_redirect_target())


@payroll_bp.route("/runs/bulk/distribute", methods=["POST"])
@role_required(*PAYROLL_ROLES)
def bulk_distribute():
    from app.distribution.confirm import bulk_confirm_url, needs_confirm
    from app.distribution.queue import enqueue_distribution
    from app.models import CHANNEL_AUTO

    # An auto send shows who it reaches first, as it does on a single run.
    if request.form.getlist("run_ids") and needs_confirm(CHANNEL_AUTO, request.form):
        return redirect(bulk_confirm_url(request.form))
    done, skipped = _bulk_apply(
        request.form.getlist("run_ids"),
        can_distribute_run,
        lambda run: enqueue_distribution(run, CHANNEL_AUTO, False, current_user),
        "distribute",
    )
    if done:
        total = sum(result["total"] for _run, result in done)
        flash(
            f"Bulk distribute: {len(done)} run(s) queued — {total} payslip(s) will be sent "
            "shortly.",
            "success",
        )
    elif not skipped:
        flash("No runs selected for bulk distribute.", "warning")
    _flash_skipped(skipped, "distribute")
    return redirect(_bulk_redirect_target())


@payroll_bp.route("/runs/<int:run_id>/mark-paid", methods=["POST"])
@role_required(*MARK_PROCESSED_ROLES)
def mark_paid(run_id):
    payroll_run = db.get_or_404(PayrollRun, run_id)
    payroll_run.status = PROCESSED
    record_audit("Payroll processed", payroll_run, "Payroll marked as processed.")
    db.session.commit()
    flash("Payroll marked as processed.", "success")
    return redirect(url_for("payroll.detail", run_id=run_id))


# Hard delete is deliberately narrow: only runs that never moved money or
# reached a worker qualify. The status gate (DELETABLE_STATUSES) now lives in
# app/payroll_status.py alongside the other lifecycle status groupings and is
# re-exported into this module via the import above, so the delete route, the
# can_delete_run predicate, and this blocker check share one source of truth.
def payroll_run_record_blockers(payroll_run):
    """Record-level reasons a run may NOT be purged: real downstream financial
    artifacts (a payment voucher, remittances, already-sent payslips, linked
    expenses) that must never be silently destroyed. Independent of run status —
    these hold whether the run is a Draft or Approved. Empty list => safe to purge.

    Split out of :func:`payroll_run_delete_blockers` so the client-plane replace
    flow can relax the *status* gate (a client may replace their own non-closed
    run) while still honouring these hard, money-record blockers."""
    blockers = []
    if payroll_run.voucher:
        blockers.append(
            f"a payment voucher exists ({payroll_run.voucher.voucher_number})"
        )
    if payroll_run.remittances:
        blockers.append(f"{len(payroll_run.remittances)} remittance record(s) exist")
    sent_deliveries = PayslipDelivery.query.filter_by(
        payroll_run_id=payroll_run.id, status=DELIVERY_SENT
    ).count()
    if sent_deliveries:
        blockers.append(
            f"{sent_deliveries} payslip(s) were already sent to workers"
        )
    # Not in the original spec but required by the schema: Expense rows hold a
    # plain FK to payroll_run with no cascade, so deleting past them would
    # raise IntegrityError — and they are money records in their own right.
    linked_expenses = Expense.query.filter_by(payroll_run_id=payroll_run.id).count()
    if linked_expenses:
        blockers.append(f"{linked_expenses} expense record(s) are linked to this run")
    return blockers


def payroll_run_delete_blockers(payroll_run):
    """Why this run may NOT be hard-deleted (the operator delete gate), as
    human-readable reasons. The status gate (only Draft/Previewed/Rejected) plus
    the record-level blockers. Empty list means deletion is allowed. Behaviour is
    unchanged from before the record/status split — status reason stays first."""
    blockers = []
    if payroll_run.status not in DELETABLE_STATUSES:
        blockers.append(
            f"run status is {payroll_run.status} "
            "(only Draft or Rejected runs can be deleted)"
        )
    blockers.extend(payroll_run_record_blockers(payroll_run))
    return blockers


def purge_payroll_run(payroll_run):
    """Irreversibly delete a run and its dependent rows. The caller MUST have
    already checked the appropriate blockers (operator delete gate, or the
    client replace gate). Does NOT commit — the caller owns the transaction so a
    delete-and-recreate replace is atomic.

    Order matters: PayslipDelivery, RawPayEntry and RawUploadArchive carry
    non-nullable FKs to payroll_run with no DB-side cascade, so they go first;
    ImportBatch rows for the run are removed too (these are the "Previewed"
    leftovers this feature exists to clean up). PayrollItem rows are handled by
    the relationship's own delete-orphan cascade — no extra code."""
    client = payroll_run.client_company
    record_audit(
        "Payroll run hard-deleted",
        payroll_run,
        f"Deleted run #{payroll_run.id} {client.name if client else 'no client'} "
        f"{payroll_run.month} {payroll_run.year} (status {payroll_run.status}): "
        f"workers={payroll_run.total_workers} gross={payroll_run.total_gross_pay} "
        f"net={payroll_run.total_net_pay} paye={payroll_run.total_paye} "
        f"ssnit={payroll_run.total_ssnit}. Source file: "
        f"{payroll_run.source_filename or 'n/a'}.",
    )

    PayslipDelivery.query.filter_by(payroll_run_id=payroll_run.id).delete()
    RawPayEntry.query.filter_by(payroll_run_id=payroll_run.id).delete()
    # RawUploadArchive stores the original workbook bytes behind a NOT-NULL FK to
    # the run with no DB-side cascade. Every Raw Engine seed writes one, so
    # without this delete, removing a raw run raised IntegrityError -> 500.
    # Removed here — the archive is worthless without its run.
    RawUploadArchive.query.filter_by(payroll_run_id=payroll_run.id).delete()
    ImportBatch.query.filter_by(payroll_run_id=payroll_run.id).delete()
    db.session.delete(payroll_run)  # PayrollItems cascade via the relationship


def hard_delete_payroll_run(payroll_run):
    """Operator hard delete: refuse if the delete gate blocks (status + record
    blockers), otherwise purge. Returns ``(True, None)`` or ``(False, reason)``.
    Does NOT commit — the caller owns the transaction so the replace-existing
    flow can delete-and-recreate atomically."""
    blockers = payroll_run_delete_blockers(payroll_run)
    if blockers:
        return False, "; ".join(blockers)
    purge_payroll_run(payroll_run)
    return True, None


# Deletion is more sensitive than export: it destroys payroll history, so it
# is restricted to admin and MD (see DELETE_ROLES in app/permissions.py).
# accounts_officer/payroll_officer keep their export access but cannot erase runs.
@payroll_bp.route("/runs/<int:run_id>/delete", methods=["POST"])
@role_required(*DELETE_ROLES)
def delete_run(run_id):
    payroll_run = db.get_or_404(PayrollRun, run_id)
    label = (
        f"{payroll_run.client_company.name if payroll_run.client_company else 'Run'} "
        f"{payroll_run.month} {payroll_run.year}"
    )
    ok, reason = hard_delete_payroll_run(payroll_run)
    if not ok:
        flash(f"Cannot delete {label}: {reason}.", "danger")
        return redirect(url_for("payroll.detail", run_id=run_id))
    db.session.commit()
    flash(f"Payroll run {label} permanently deleted.", "success")
    return redirect(url_for("payroll.runs"))


# --- Reports & exports --------------------------------------------------------
# Phase 5, Task 5.3. The operator's four exports used to be four identically
# weighted buttons on the run page with no grouping, no preview and — when an
# export was going to produce a thin or empty workbook — no reason given.
# client/run_reports.html already had the right pattern; this is the same
# pattern, from the same macros (macros/reports.html).


@payroll_bp.route("/runs/<int:run_id>/reports")
@role_required(*PAYROLL_ROLES)
def run_reports(run_id):
    from app.excel_utils import bank_listing_groups

    run = db.get_or_404(PayrollRun, run_id)
    bank_groups, bank_grand_total = bank_listing_groups(run)
    return render_template(
        "payroll_run_reports.html",
        payroll_run=run,
        bank_groups=bank_groups,
        bank_grand_total=bank_grand_total,
        # The bureau, where there is one, is the employer of record on
        # operator-side exports; the tenant's own copy carries the tenant's name
        # instead (see app/client/reports.py::_employer_name). Same engine,
        # different letterhead, and that difference is deliberate. This preview
        # must name whoever the download below will name.
        employer_name=employer_for_run(run),
        has_rows=run.item_count > 0,
        pensions=pension_files.overviews(run),
    )


@payroll_bp.route("/runs/<int:run_id>/export")
@role_required(*PAYROLL_ROLES)
def export(run_id):
    payroll_run = db.get_or_404(PayrollRun, run_id)
    file_path = export_payroll_run(payroll_run, current_app.config["EXPORT_FOLDER"])
    payroll_run.status = PROCESSED
    record_audit("Payroll export", payroll_run, "Payroll exported and marked as processed.")
    db.session.commit()
    return send_file(file_path, as_attachment=True)


@payroll_bp.route("/runs/<int:run_id>/export/bank-listing")
@role_required(*PAYROLL_ROLES)
def export_bank_listing_route(run_id):
    """Bank transfer batch listing grouped by bank_name — generated from the
    run's items, not a hand-maintained sheet."""
    payroll_run = db.get_or_404(PayrollRun, run_id)
    file_path = export_bank_listing(payroll_run, current_app.config["EXPORT_FOLDER"])
    record_audit("Bank listing export", payroll_run, "Bank transfer listing generated.")
    db.session.commit()
    return send_file(file_path, as_attachment=True)


@payroll_bp.route("/runs/<int:run_id>/export/wages-sheet")
@role_required(*PAYROLL_ROLES)
def export_wages_sheet_route(run_id):
    """Wages Sheet (ACS "WAGE SHT" layout) for the run — 17 columns plus
    totals, generated from the run's items."""
    payroll_run = db.get_or_404(PayrollRun, run_id)
    file_path = export_wages_sheet(payroll_run, current_app.config["EXPORT_FOLDER"])
    record_audit("Wages sheet export", payroll_run, "Wages sheet generated.")
    db.session.commit()
    return send_file(file_path, as_attachment=True)


@payroll_bp.route("/runs/<int:run_id>/export/gra-paye")
@role_required(*PAYROLL_ROLES)
def export_gra_paye_route(run_id):
    """GRA Employer's Monthly Tax Deductions Schedule (P.A.Y.E.) for the run."""
    payroll_run = db.get_or_404(PayrollRun, run_id)
    # The TIN and tax office are the bureau's, so they go only on a form that
    # names the bureau. Without one they stay blank for the firm to fill in.
    has_bureau = bool(operator_employer_name())
    file_path = export_gra_paye_schedule(
        payroll_run,
        current_app.config["EXPORT_FOLDER"],
        employer_tin=os.getenv("CHRISNAT_EMPLOYER_TIN", "") if has_bureau else "",
        tax_office=os.getenv("CHRISNAT_TAX_OFFICE", "") if has_bureau else "",
    )
    record_audit("GRA PAYE schedule export", payroll_run, "GRA PAYE schedule generated.")
    db.session.commit()
    return send_file(file_path, as_attachment=True)


@payroll_bp.route("/runs/<int:run_id>/export/ssnit")
@role_required(*PAYROLL_ROLES)
def export_ssnit_route(run_id):
    """SSNIT's monthly contribution report (Tier 1, 13.5%) for the run."""
    return _export_pension_file(run_id, "ssnit")


@payroll_bp.route("/runs/<int:run_id>/export/tier-2")
@role_required(*PAYROLL_ROLES)
def export_tier_2_route(run_id):
    """The Tier 2 trustee's monthly contribution report (5%) for the run."""
    return _export_pension_file(run_id, "tier-2")


def _export_pension_file(run_id, kind):
    payroll_run = db.get_or_404(PayrollRun, run_id)
    blocked = pension_files.overview(payroll_run, kind)["blocked"]
    if blocked:
        flash(blocked, "warning")
        return redirect(url_for("payroll.run_reports", run_id=run_id))
    file_path = pension_files.export_pension_file(
        payroll_run, kind, current_app.config["EXPORT_FOLDER"], employer_for_run(payroll_run)
    )
    title = pension_files.FILES[kind].title
    record_audit(f"{title} export", payroll_run, f"{title} generated.")
    db.session.commit()
    return send_file(file_path, as_attachment=True)


@payroll_bp.route("/items/<int:item_id>/payslip")
@role_required(*PAYROLL_ROLES)
def payslip(item_id):
    payroll_item = db.get_or_404(PayrollItem, item_id)
    file_path = generate_payslip_pdf(payroll_item, current_app.config["EXPORT_FOLDER"])
    return send_file(
        file_path,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=os.path.basename(file_path),
    )
