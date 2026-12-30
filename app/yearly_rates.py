"""The yearly SSNIT limits: is this year's notice confirmed, and what waits on it.

SSNIT publishes its minimum and maximum insurable earnings each January. The
calculator refuses a run whose year the rates in force were not confirmed for
(``StatutoryRate.ssnit_limits_year``), even when the amounts turn out not to have
changed, because nothing else tells "still the same" from "nobody has looked".

This module says when that confirmation is due, records it as an ordinary dated
rate version, and works out the runs that were waiting for it. The page is
``statutory.yearly``; app.statutory remains the place for every other change.

Only the default rates are confirmed here. A newer default replaces a bureau's
older override (``StatutoryRate.active_for``), so one confirmation covers every
company; a bureau that wants different limits still adds its own version.
"""

from datetime import date, datetime, timezone

from flask import current_app
from flask_login import current_user

from app import db
from app.audit import record_audit
from app.models import PayrollRun, StatutoryRate, utc_now
from app.payroll_calculations.deductions import LIMITS_NOT_CONFIRMED
from app.payroll_status import DRAFT, HELD, PENDING_APPROVAL

# SSNIT's notice for a year has come out in the January of that year, and the
# first runs of the year can arrive before it. A month's warning is enough to
# plan for that without nagging all autumn.
REMIND_FROM_MONTH = 12

FIELDS = ("ssnit_min_insurable", "ssnit_max_insurable", "ssnit_min_monthly_remittance")
# A limit that moves by more than this in one year is more likely a slip of the
# decimal point than a change in the law, so it has to be confirmed twice.
UNUSUAL_CHANGE = 0.5
# SSNIT's own share of the contribution (deductions.py works out the same 13.5%).
# The published figures are rounded: 2026's 79.40 is 0.06% above 13.5% of 587.80.
TIER_1_SHARE = 0.135
PAYMENT_TOLERANCE = 0.02

# Never copied from one version to the next: what makes a version itself.
_OWN_COLUMNS = {
    "id", "effective_from", "bureau_id", "notes", "created_by", "created_at", "updated_at", "updated_by",
}


class YearlyRatesError(Exception):
    """The year cannot be confirmed as asked. The message is for the person asking."""


def today():
    return date.today()


# --- what is due ------------------------------------------------------------------


def covers(rate, year):
    """Whether ``rate`` can calculate a run in ``year``.

    Versions from before the deduction checks (policy 0) have no yearly limits."""
    return (rate.deductions_policy_version or 0) < 1 or rate.ssnit_limits_year == year


def outstanding_year(day=None):
    """The year whose SSNIT limits need confirming, or None.

    This year first: its runs are being held already. Next year from December."""
    day = day or today()
    rate = StatutoryRate.active_for(day)
    if rate is not None and not covers(rate, day.year):
        return day.year
    if day.month >= REMIND_FROM_MONTH:
        rate = StatutoryRate.active_for(date(day.year + 1, 1, 1))
        if rate is not None and not covers(rate, day.year + 1):
            return day.year + 1
    return None


def latest_confirmed():
    """The default version whose limits a new year is compared with."""
    return (
        StatutoryRate.query.filter(StatutoryRate.bureau_id.is_(None))
        .order_by(StatutoryRate.ssnit_limits_year.desc(), StatutoryRate.effective_from.desc())
        .first()
    )


# --- confirming ---------------------------------------------------------------------


def doubts(previous, limits, labels):
    """``{field: question}`` for figures that look like a slip. They may still be
    right, so the page asks for a second yes rather than refusing them."""
    found = {}
    for name in FIELDS:
        before = getattr(previous, name)
        if before and abs(limits[name] - before) / before > UNUSUAL_CHANGE:
            found[name] = (f"{labels[name]} would go from GHS {before:,.2f} to GHS {limits[name]:,.2f}, "
                           "a big change for one year. Check the decimal point.")
    # The least monthly payment is Tier 1's 13.5% of the least insurable pay, which
    # catches the one figure of the three that is easy to leave at last year's.
    payment, minimum = limits["ssnit_min_monthly_remittance"], limits["ssnit_min_insurable"]
    expected = minimum * TIER_1_SHARE
    if "ssnit_min_insurable" not in found and abs(payment - expected) / expected > PAYMENT_TOLERANCE:
        found["ssnit_min_monthly_remittance"] = (
            f"{labels['ssnit_min_monthly_remittance']} is normally 13.5% of the minimum earnings, about "
            f"GHS {expected:,.2f}. You entered GHS {payment:,.2f}.")
    return found


def confirm(year, limits, source=""):
    """Record ``limits`` as the ones SSNIT set for ``year``. Caller commits.

    Adds a default version from 1 January, a copy of the one in force that day in
    everything but the limits. If a default version already starts within the year
    (new PAYE bands entered early, say) it takes the limits too, or the year would
    be covered in January and refused again from that version's start date.
    """
    from app.statutory import rate_locks

    first_day = date(year, 1, 1)
    base = StatutoryRate.active_for(first_day)
    if base is None:
        raise YearlyRatesError("There are no rates to carry forward. Add a rate version first.")
    within = StatutoryRate.query.filter(
        StatutoryRate.bureau_id.is_(None),
        StatutoryRate.effective_from >= first_day,
        StatutoryRate.effective_from <= date(year, 12, 31),
    ).all()
    locks = rate_locks()
    stale = [v for v in within if not covers(v, year)]
    for version in stale:
        if version.id in locks:
            raise YearlyRatesError(
                f"The version effective {version.effective_from.strftime('%d %b %Y')} is locked, because "
                "approved payroll uses it. Copy it as a new version on the Statutory rates page instead."
            )

    same = all(limits[name] == getattr(base, name) for name in FIELDS)
    note = f"SSNIT limits for {year} confirmed: " + (
        f"the same as {base.ssnit_limits_year}." if same else "changed from "
        f"{base.ssnit_limits_year}."
    )
    if source:
        note += f" Source: {source}"

    touched = []
    if base.effective_from < first_day:
        carried = {
            column.name: getattr(base, column.name)
            for column in StatutoryRate.__table__.columns if column.name not in _OWN_COLUMNS
        }
        carried.update(limits, ssnit_limits_year=year)
        added = StatutoryRate(effective_from=first_day, notes=note, created_by=current_user.id, **carried)
        db.session.add(added)
        touched.append(added)
    for version in stale:
        for name in FIELDS:
            setattr(version, name, limits[name])
        version.ssnit_limits_year = year
        version.notes = f"{version.notes} {note}" if version.notes else note
        version.updated_at, version.updated_by = utc_now(), current_user.id
        touched.append(version)
    db.session.flush()
    record_audit(
        "Yearly SSNIT limits confirmed",
        touched[0] if touched else base,
        f"{note} Minimum {limits['ssnit_min_insurable']:,.2f}, maximum "
        f"{limits['ssnit_max_insurable']:,.2f}, least monthly payment "
        f"{limits['ssnit_min_monthly_remittance']:,.2f}.",
    )
    return same


# --- the runs that were waiting -------------------------------------------------------


def waiting_runs():
    """Runs refused for want of the year's limits, in a year the rates now cover.

    A run that failed for its own reasons, such as a salary outside the range, is
    not waiting for anything here: confirming the year would not put it right.
    """
    runs = (
        PayrollRun.query.filter(
            PayrollRun.calculation_error.startswith(LIMITS_NOT_CONFIRMED),
            PayrollRun.status.in_((DRAFT, PENDING_APPROVAL, HELD)),
            db.or_(PayrollRun.upload_type.is_(None), PayrollRun.upload_type != "raw"),
        )
        .order_by(PayrollRun.id)
        .all()
    )
    ready = []
    for run in runs:
        rate = _rate_for(run)
        if rate is not None and covers(rate, run.year):
            ready.append(run)
    return ready


def _rate_for(run):
    from app.payroll_calculations import bureau_id_for_run, period_start

    try:
        return StatutoryRate.active_for(period_start(run.month, run.year), bureau_id=bureau_id_for_run(run))
    except (TypeError, ValueError):
        return None


def calculate_waiting():
    """Work out the tax on every waiting run. Returns ``(done, still_failing)``.

    A held run goes back through the risk check, so one that was held only for its
    tax is accepted, and one that stays held says why today, not that the limits
    are missing. Each run commits by itself: one that still fails must not undo
    the others.
    """
    from app.oversight import score
    from app.payroll import _calculation_error_text, recalculate_salaried_items, refresh_run_totals

    done, failing = [], []
    for run_id in [run.id for run in waiting_runs()]:
        run = db.session.get(PayrollRun, run_id)
        rate = _rate_for(run)
        try:
            # Stamped here because statutory_rate_for_run stamps only runs that are
            # open for editing, and a held one is not.
            run.statutory_rate_id = rate.id
            recalculate_salaried_items(run, rate)
            run.calculation_error = None
            db.session.flush()
            refresh_run_totals(run)
            record_audit(
                "Payroll calculated", run,
                f"Worked out for {run.total_workers} workers once the {run.year} SSNIT limits were "
                f"confirmed. Statutory rates effective {rate.effective_from.isoformat()}.",
            )
            db.session.flush()
            done.append(run)
        except Exception as exc:  # noqa: BLE001 - report it and carry on with the rest
            db.session.rollback()
            current_app.logger.exception("[yearly-rates] run %s could not be calculated", run_id)
            run = db.session.get(PayrollRun, run_id)
            run.calculation_error = _calculation_error_text(exc)
            failing.append(run)
        if run.status == HELD:
            score(run, when=datetime.now(timezone.utc))
        db.session.commit()
    return done, failing
