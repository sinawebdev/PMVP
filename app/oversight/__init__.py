"""Platform oversight — the risk-gate control plane (Payrolla Phase 5).

Platform-only (``@platform_required``) routes for the operator who watches over
every tenant's runs:

  * ``/oversight/risk``                  — every run currently HELD, across tenants
  * ``/oversight/runs/<id>/risk-check``  — (re)score a run through the risk gate
  * ``/oversight/runs/<id>/release``     — release a HELD run into approval

Scoring lives in :mod:`app.risk` (pure/deterministic). These routes own the
PayrollRun.status lifecycle transition and the audit trail, and commit once.
This is oversight *above* tenants, so it intentionally spans all client
companies — hence platform-only, never tenant-scoped.
"""

from datetime import datetime, timezone

from flask import Blueprint, flash, redirect, render_template, request, url_for

from app import db
from app.audit import record_audit
from app.events import record_event, tenant_users
from app.paging import paginate
from app.models import PayrollRun
from app.payroll_status import AUTO_ACCEPTED, HELD, PENDING_APPROVAL, RISK_GATED_STATUSES
from app.risk import (
    DEFAULT_QUEUE_ORDER,
    FIRST_N_RUNS_HELD,
    HEADCOUNT_SWING_PCT,
    NET_PAY_VARIANCE_PCT,
    QUEUE_ORDERS,
    apply_risk_gate,
    held_runs,
    held_runs_query,
    queue_rows,
    queue_summary,
    release_risk_hold,
)
from app.tenancy import platform_required

oversight_bp = Blueprint("oversight", __name__, url_prefix="/oversight")


@oversight_bp.route("/risk")
@platform_required
def risk_queue():
    """Every held run — the platform review queue.

    Shares app.risk's held-run criterion with the operator dashboard's counters
    and Held panel, so the queue and the dashboard can never report different
    totals.

    Ordered longest-held first by default (see risk.QUEUE_ORDERS): this is work
    waiting on a human, and the run at the top should be the client who has been
    unable to pay their staff for longest. The order is a query parameter, so a
    reviewer who wants to clear the largest payrolls first can, and the URL
    reproduces whichever view they chose."""
    order = request.args.get("order", DEFAULT_QUEUE_ORDER)
    if order not in QUEUE_ORDERS:
        order = DEFAULT_QUEUE_ORDER
    page = paginate(held_runs_query(order=order))
    return render_template(
        "oversight/risk_queue.html",
        rows=queue_rows(page.items),
        page=page,
        total=page.total,
        summary=queue_summary(),
        order=order,
        orders=QUEUE_ORDERS,
        thresholds={
            "first_runs": FIRST_N_RUNS_HELD,
            "net_pay_pct": int(NET_PAY_VARIANCE_PCT * 100),
            "headcount_pct": int(HEADCOUNT_SWING_PCT * 100),
        },
    )


def score(run, when):
    """Put ``run`` through the risk gate, move it to Held or Auto-Accepted, and
    record why. Returns the verdict. Caller commits."""
    verdict = apply_risk_gate(run, when=when)
    run.status = HELD if verdict.held else AUTO_ACCEPTED
    reasons = verdict.reasons_text() or "No rule tripped."
    record_audit("Risk gate evaluated", run, f"Verdict: {verdict.status}. {reasons}")
    # Append a domain event and notify the client's users so a hold is visible
    # to the tenant, not just to the platform.
    record_event(
        "run.risk_held" if verdict.held else "run.risk_accepted",
        summary=f"{run.month} {run.year}: {reasons}",
        subject=run,
        level="warning" if verdict.held else "success",
        payload={"status": verdict.status, "reasons": verdict.reasons},
        recipients=tenant_users(run.client_company_id) if verdict.held else None,
    )
    return verdict


@oversight_bp.route("/runs/<int:run_id>/risk-check", methods=["POST"])
@platform_required
def risk_check(run_id):
    """Score (or re-score) a run through the risk gate and park it accordingly."""
    run = db.get_or_404(PayrollRun, run_id)
    if run.status not in RISK_GATED_STATUSES:
        flash(
            f"Run is {run.status}; the risk gate only applies before approval.",
            "warning",
        )
        return redirect(url_for("payroll.detail", run_id=run.id))
    verdict = score(run, when=datetime.now(timezone.utc))
    db.session.commit()
    if verdict.held:
        flash("Run held for review — a risk rule was tripped.", "warning")
    else:
        flash("Run auto-accepted — no risk rule tripped.", "success")
    return redirect(url_for("payroll.detail", run_id=run.id))


@oversight_bp.route("/runs/<int:run_id>/release", methods=["POST"])
@platform_required
def release_hold(run_id):
    """Release a HELD run into the operator approval queue (Pending Approval)."""
    run = db.get_or_404(PayrollRun, run_id)
    if run.status != HELD:
        flash("Only a held run can be released.", "warning")
        return redirect(url_for("payroll.detail", run_id=run.id))
    run.status = PENDING_APPROVAL
    # Clear the hold from the persisted verdict in the SAME transaction as the
    # status move. Without this, risk_status stays 'held' and every indicator
    # derived from it (dashboard counters, the run's risk badge, the tenant's own
    # run page) keeps showing a hold that has already been released.
    release_risk_hold(run)
    note = (request.form.get("notes") or "").strip()
    record_audit(
        "Risk hold released",
        run,
        f"Released to Pending Approval by oversight. {note}".strip(),
    )
    record_event(
        "run.hold_released",
        summary=f"{run.month} {run.year} payroll released for approval. {note}".strip(),
        subject=run,
        level="info",
        recipients=tenant_users(run.client_company_id),
    )
    db.session.commit()
    flash("Hold released — run moved to Pending Approval.", "success")
    return redirect(url_for("payroll.detail", run_id=run.id))
