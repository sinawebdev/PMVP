"""The SSNIT and Tier 2 contribution reports (app.pension_files)."""

import os
import tempfile
import unittest
from datetime import date

os.environ["SKIP_DOTENV"] = "true"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["SEED_DEMO_DATA"] = "true"
os.environ["PERSISTENCE_REQUIRED"] = "false"

from openpyxl import load_workbook  # noqa: E402

from app import create_app, db, pension_files  # noqa: E402
from app.models import AuditTrail, ClientCompany, Employee, PayrollItem, PayrollRun, StatutoryRate  # noqa: E402
from app.payroll import recalculate_salaried_items, refresh_run_totals  # noqa: E402
from app.payroll_status import APPROVED  # noqa: E402


class PensionFilesTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.client = self.app.test_client()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.app.config["EXPORT_FOLDER"] = self.folder.name
        self.contoso = ClientCompany.query.filter_by(company_code="CONTOSO").one()
        # 2,000 and 600.15: the second is a pay whose halves round apart.
        self.run = self._run("November", 2026, [("Yaa Boateng", 2000), ("Ama Owusu", 600.15), ("Kofi Unpaid", 0)])
        recalculate_salaried_items(self.run, StatutoryRate.active_for(date(2026, 11, 1)))
        refresh_run_totals(self.run)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def _run(self, month, year, workers, **item_fields):
        run = PayrollRun(month=month, year=year, status=APPROVED, client_company_id=self.contoso.id,
                         total_workers=len(workers), upload_type="standard")
        db.session.add(run)
        db.session.flush()
        for number, (name, basic) in enumerate(workers, start=1):
            worker = Employee(staff_id=f"P{run.id}-{number}", full_name=name, client_company_id=self.contoso.id)
            db.session.add(worker)
            db.session.flush()
            db.session.add(PayrollItem(
                payroll_run_id=run.id, employee_id=worker.id, staff_id=worker.staff_id, full_name=name,
                basic_salary=basic, gross_pay=basic, net_pay=basic,
                ghana_card_number=f"GHA-70000000{number}-1", ssnit_number=f"C01{number}", **item_fields,
            ))
        db.session.commit()
        return run

    def _login(self, email):
        self.assertEqual(self.client.post("/login", data={"email": email, "password": "password123"}).status_code, 302)

    def _sheet(self, kind, run=None):
        path = pension_files.export_pension_file(run or self.run, kind, self.folder.name, "Contoso Ltd")
        rows = [list(row) for row in load_workbook(path).active.iter_rows(values_only=True)]
        start = next(i for i, row in enumerate(rows) if row[0] == "No.")
        return [row[0] for row in rows[:start] if row[0]], rows[start], rows[start + 1:]


class FileTests(PensionFilesTestCase):
    def test_ssnit_file_lists_each_contributor_and_the_total(self):
        above, headings, rows = self._sheet("ssnit")
        self.assertEqual(headings, ["No.", "Ghana Card Number", "SSNIT Number", "Full Name",
                                    "Basic Salary (GHS)", "Tier 1 Contribution, 13.5% (GHS)"])
        self.assertEqual(rows, [
            [1, "GHA-700000002-1", "C012", "Ama Owusu", 600.15, 81.02],
            [2, "GHA-700000001-1", "C011", "Yaa Boateng", 2000, 270],
            [None, "TOTALS", None, None, 2600.15, 351.02],
        ])
        self.assertEqual(above[:2], ["Contoso Ltd", "SSNIT Contribution Report November 2026"])
        for line in ("SSNIT employer number:", "Contributors: 2", "Total to pay: GHS 351.02", "Pay by: 14 December 2026"):
            self.assertIn(line, above)

    def test_tier_2_file_has_every_field_the_regulator_asks_for(self):
        above, headings, rows = self._sheet("tier-2")
        self.assertEqual(headings, ["No.", "Full Name", "Scheme Enrolment Number", "Ghana Card Number", "SSNIT Number",
                                    "Staff Number", "Basic Salary (GHS)", "Tier 2 Contribution, 5% (GHS)"])
        self.assertEqual(rows[1], [2, "Yaa Boateng", None, "GHA-700000001-1", "C011", f"P{self.run.id}-1", 2000, 100])
        self.assertEqual(rows[2][-2:], [2600.15, 130.01])
        self.assertIn("Scheme and trustee:", above)

    def test_the_two_files_pay_over_what_the_run_worked_out(self):
        ssnit, tier_2 = (pension_files.overview(self.run, kind)["total"] for kind in ("ssnit", "tier-2"))
        worked_out = sum(item.ssnit + item.ssf_employer for item in self.run.items)
        # Within a pesewa a worker: each half is rounded on its own (deductions.py).
        self.assertAlmostEqual(ssnit + tier_2, worked_out, delta=0.02)

    def test_a_run_from_before_the_split_was_saved(self):
        old = self._run("July", 2026, [("Old Hand", 1000)], ssnit=55, ssf_employer=130)
        self.assertEqual(self._sheet("ssnit", old)[2][0][-1], 135)
        self.assertEqual(self._sheet("tier-2", old)[2][0][-1], 50)

    def test_december_is_paid_in_january(self):
        december = self._run("December", 2026, [("Yaa Boateng", 2000)])
        self.assertEqual(pension_files.pay_by(december), date(2027, 1, 14))
        december.month = "Smarch"
        self.assertIsNone(pension_files.pay_by(december))


class PageTests(PensionFilesTestCase):
    PORTALS = (("admin@contoso.com", "/company"), ("admin@payrolla.com", "/payroll"))

    def _each_portal(self):
        for email, prefix in self.PORTALS:
            with self.subTest(portal=prefix):
                self._login(email)
                yield f"{prefix}/runs/{self.run.id}"
                self.client.get("/logout")

    def test_both_portals_preview_and_download(self):
        for base in self._each_portal():
            page = self.client.get(f"{base}/reports").get_data(as_text=True)
            for text in ("351.02", "130.01", "14 December 2026", "1 worker on this run is not in the file"):
                self.assertIn(text, page)
            self.assertNotIn("no Ghana Card or SSNIT number", page)
            for kind, name in (("ssnit", "SSNIT_Contribution_Report"), ("tier-2", "Tier_2_Contribution_Report")):
                self.assertIn(f'href="{base}/export/{kind}"', page)
                response = self.client.get(f"{base}/export/{kind}")
                self.assertEqual(response.status_code, 200)
                self.assertIn(f"{name}_November_2026.xlsx", response.headers["Content-Disposition"])
        self.assertEqual(AuditTrail.query.filter(AuditTrail.action.like("%Contribution Report export")).count(), 4)

    def test_a_worker_with_neither_number_is_named_until_the_roster_has_one(self):
        item = next(i for i in self.run.items if i.full_name == "Ama Owusu")
        item.ghana_card_number, item.ssnit_number = None, ""
        db.session.commit()
        self.assertEqual(pension_files.overview(self.run, "ssnit")["missing"], ["Ama Owusu"])
        for base in self._each_portal():
            self.assertIn("1 worker has no Ghana Card or SSNIT number",
                          self.client.get(f"{base}/reports").get_data(as_text=True))
        item.employee.ghana_card_number = "GHA-711111111-1"
        db.session.commit()
        self.assertEqual(pension_files.overview(self.run, "ssnit")["missing"], [])
        self.assertEqual(self._sheet("ssnit")[2][0][1], "GHA-711111111-1")

    def test_a_run_whose_tax_failed_offers_no_file(self):
        self.run.calculation_error = "Confirm SSNIT limits for this payroll year."
        db.session.commit()
        for base in self._each_portal():
            page = self.client.get(f"{base}/reports").get_data(as_text=True)
            self.assertIn("could not be worked out", page)
            for kind in ("ssnit", "tier-2"):
                self.assertNotIn(f'href="{base}/export/{kind}"', page)
                response = self.client.get(f"{base}/export/{kind}")
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.headers["Location"].endswith("/reports"))


if __name__ == "__main__":
    unittest.main()
