"""The two pension files an employer sends every month.

Of the 18.5% worked out on each worker's basic salary, 13.5% goes to SSNIT
(Tier 1) and 5% to the trustee of the firm's own Tier 2 scheme. They are paid to
different places, so they are separate files.

What each must carry comes from the bodies that receive it:

- SSNIT wants a contribution report with every payment, listing each worker's
  name, number and contribution (ssnit.org.gh, "Become an Employer"). The Ghana
  Card number is the one it uses now; the older SSNIT number goes beside it.
- NPRA/GD/PAY/01/13, section 7.3, sets out the Tier 2 report: serial number,
  name, enrolment number, staff number, basic salary and the 5%, covered by a
  remittance statement. The lines above the table are that statement.

Neither publishes a file layout, and each trustee has its own preference, so the
columns live in ``FILES`` and nowhere else.

Figures are the ones saved when the run was calculated, never worked out again
from today's rates.
"""

from dataclasses import dataclass
from datetime import date

from openpyxl.styles import Font

from app.excel_utils import create_workbook, save_workbook, slug_filename, write_table
from app.money import D, money
from app.payroll_calculations import period_start

TIER_1_SHARE, TIER_2_SHARE = D("0.135"), D("0.05")
PAY_BY_DAY = 14  # of the month after, for both (Act 766, section 3)


@dataclass(frozen=True)
class Contributor:
    full_name: str
    staff_id: str
    ghana_card: str
    ssnit_number: str
    basic: float
    amount: float


@dataclass(frozen=True)
class PensionFile:
    title: str
    amount_of: str      # the PayrollItem column holding the saved contribution
    share: object       # the same share of basic, for runs that never saved it
    fill_in: tuple      # lines left for the employer, which Payrolla does not hold
    columns: tuple      # (heading, value of a Contributor); the row number comes first


_BASIC = ("Basic Salary (GHS)", lambda c: c.basic)

FILES = {
    "ssnit": PensionFile(
        title="SSNIT Contribution Report",
        amount_of="ssnit_remittance",
        share=TIER_1_SHARE,
        fill_in=("SSNIT employer number:",),
        columns=(
            ("Ghana Card Number", lambda c: c.ghana_card),
            ("SSNIT Number", lambda c: c.ssnit_number),
            ("Full Name", lambda c: c.full_name),
            _BASIC,
            ("Tier 1 Contribution, 13.5% (GHS)", lambda c: c.amount),
        ),
    ),
    "tier-2": PensionFile(
        title="Tier 2 Contribution Report",
        amount_of="tier_2_remittance",
        share=TIER_2_SHARE,
        fill_in=("Scheme and trustee:", "Scheme employer number:"),
        columns=(
            ("Full Name", lambda c: c.full_name),
            ("Scheme Enrolment Number", lambda c: ""),
            ("Ghana Card Number", lambda c: c.ghana_card),
            ("SSNIT Number", lambda c: c.ssnit_number),
            ("Staff Number", lambda c: c.staff_id),
            _BASIC,
            ("Tier 2 Contribution, 5% (GHS)", lambda c: c.amount),
        ),
    ),
}


def _amount(item, file):
    if item.deductions_policy_version:
        return money(getattr(item, file.amount_of))
    # Runs from before September 2026 saved the SSNIT taken but not this split.
    return money(D(item.basic_salary) * file.share) if (item.ssnit or 0) > 0 else 0.0


def contributors(run, kind):
    """Everyone on ``run`` with a contribution, in the order of the other reports."""
    file, rows = FILES[kind], []
    for item in sorted(run.items, key=lambda i: (i.full_name or "").upper()):
        amount = _amount(item, file)
        if amount <= 0:
            continue
        # A number added to the roster after the run was uploaded still counts. The
        # roster is read only for a gap, so a full run costs no query per worker.
        rows.append(Contributor(
            full_name=(item.full_name or "").strip(),
            staff_id=(item.staff_id or "").strip(),
            ghana_card=(item.ghana_card_number or getattr(item.employee, "ghana_card_number", None) or "").strip(),
            ssnit_number=(item.ssnit_number or getattr(item.employee, "ssnit_number", None) or "").strip(),
            basic=money(item.basic_salary),
            amount=amount,
        ))
    return rows


def pay_by(run):
    """The last day to pay without a penalty, or None if the period is unreadable."""
    try:
        start = period_start(run.month, run.year)
    except (TypeError, ValueError):
        return None
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    return date(year, month, PAY_BY_DAY)


def overview(run, kind):
    """What the file will hold, for the page that offers it.

    ``blocked`` is why there is nothing fit to send, or None. ``missing`` names
    workers with neither number: they are in the file, but nobody could tell whose
    money it is. ``left_out`` counts workers on the run with no contribution, so
    that a shorter list than the payroll is explained."""
    rows = contributors(run, kind)
    blocked = None
    if run.calculation_error:
        blocked = ("The tax and SSNIT on this run could not be worked out, so these figures "
                   "would be wrong. Calculate the run first.")
    elif not rows:
        blocked = "No one on this run has an SSNIT contribution, so the file would be empty."
    return {
        "contributors": len(rows),
        "basic": money(sum(D(r.basic) for r in rows)),
        "total": money(sum(D(r.amount) for r in rows)),
        "pay_by": pay_by(run),
        "missing": [r.full_name or r.staff_id for r in rows if not (r.ghana_card or r.ssnit_number)],
        "left_out": len(run.items) - len(rows),
        "blocked": blocked,
    }


def overviews(run):
    return {kind: overview(run, kind) for kind in FILES}


def export_pension_file(run, kind, export_folder, employer_name):
    """Write the workbook and return its path."""
    file, rows, facts = FILES[kind], contributors(run, kind), overview(run, kind)
    client_name = run.client_company.name if run.client_company else "Client"
    workbook, sheet = create_workbook(
        f"{file.title} {run.month} {run.year}", org_name=employer_name
    )
    statement = [
        *file.fill_in,
        f"Contributors: {facts['contributors']}",
        f"Total basic salary: GHS {facts['basic']:,.2f}",
        f"Total to pay: GHS {facts['total']:,.2f}",
    ]
    if facts["pay_by"]:
        statement.append(f"Pay by: {facts['pay_by'].day} {facts['pay_by']:%B %Y}")
    for row, line in enumerate(statement, start=4):
        sheet.cell(row=row, column=1, value=line)

    header_row = 4 + len(statement) + 1
    headings = ["No.", *(heading for heading, _value in file.columns)]
    write_table(sheet, header_row, headings, [
        [number, *(value(row) for _heading, value in file.columns)]
        for number, row in enumerate(rows, start=1)
    ])
    # The lines above the table run across the sheet; the numbers need no such width.
    sheet.column_dimensions["A"].width = 6
    total_row = header_row + len(rows) + 1
    for column, value in (
        (2, "TOTALS"), (len(headings) - 1, facts["basic"]), (len(headings), facts["total"]),
    ):
        sheet.cell(row=total_row, column=column, value=value).font = Font(bold=True)
    return save_workbook(
        workbook, export_folder,
        f"{slug_filename(client_name)}_{slug_filename(file.title)}_"
        f"{slug_filename(run.month)}_{run.year}.xlsx",
    )
