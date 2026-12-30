"""The yearly SSNIT limits: when they are due, confirming them, and the runs that
were waiting (app.yearly_rates)."""

import os
import unittest
from datetime import date
from unittest import mock

os.environ["SKIP_DOTENV"] = "true"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["SEED_DEMO_DATA"] = "true"
os.environ["PERSISTENCE_REQUIRED"] = "false"

from flask import g  # noqa: E402

from app import create_app, db, yearly_rates  # noqa: E402
from app.models import (  # noqa: E402
    AuditTrail,
    Bureau,
    ClientCompany,
    Employee,
    PayrollItem,
    PayrollRun,
    StatutoryRate,
    User,
)
from app.payroll import _calculation_error_text, recalculate_salaried_items  # noqa: E402
from app.payroll_status import APPROVED, AUTO_ACCEPTED, DRAFT, HELD, PENDING_APPROVAL  # noqa: E402

ERROR = "Confirm SSNIT limits for this payroll year."
SAME = {"year": "2027", "answer": "same", "checked": "1", "source": "SSNIT notice, 14 January 2027"}
CHANGED = {**SAME, "answer": "changed", "ssnit_min_insurable": "676.08",
           "ssnit_max_insurable": "75,000", "ssnit_min_monthly_remittance": "91.30"}


class YearlyRatesTestCase(unittest.TestCase):
    DAY = date(2027, 1, 20)

    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.ctx = self.app.app_context()
        self.ctx.push()
        self._on(self.DAY)
        self.contoso = ClientCompany.query.filter_by(company_code="CONTOSO").one()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def _on(self, day):
        patcher = mock.patch("app.yearly_rates.today", return_value=day)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _as(self, email, password="password123"):
        g.pop("_login_user", None)
        client = self.app.test_client()
        self.assertEqual(client.post("/login", data={"email": email, "password": password}).status_code, 302)
        return client

    def _staff(self):
        return self._as("admin@payrolla.com")

    def _version(self, **fields):
        base = StatutoryRate.active_for(date(2026, 12, 1))
        values = {c.name: getattr(base, c.name) for c in StatutoryRate.__table__.columns
                  if c.name not in ("id", "created_at", "updated_at")}
        values.update(fields)
        row = StatutoryRate(**values)
        db.session.add(row)
        db.session.commit()
        return row

    def _run(self, status=HELD, month="January", year=2027, basic=2000.0, company=None, **fields):
        company = company or self.contoso
        run = PayrollRun(month=month, year=year, status=status, client_company_id=company.id,
                         total_workers=1, total_net_pay=basic, total_gross_pay=basic,
                         calculation_error=ERROR, risk_status="held" if status == HELD else None,
                         upload_type="standard", **fields)
        db.session.add(run)
        db.session.flush()
        worker = Employee.query.filter_by(client_company_id=company.id).first()
        db.session.add(PayrollItem(payroll_run_id=run.id, employee_id=worker.id, staff_id="Y1",
                                   full_name="Yaw Year", basic_salary=basic, gross_pay=basic, net_pay=basic))
        db.session.commit()
        return run

    def _settled_client(self):
        """Past the new-client window, with nothing closed to compare against."""
        for run in PayrollRun.query.filter_by(client_company_id=self.contoso.id):
            run.status = DRAFT
        for month in ("January", "February"):
            db.session.add(PayrollRun(month=month, year=2023, status=DRAFT, client_company_id=self.contoso.id))
        db.session.commit()


class DueTests(YearlyRatesTestCase):
    def test_due_from_december_and_urgent_once_the_year_starts(self):
        for day, expected in ((date(2026, 11, 30), None), (date(2026, 12, 1), 2027),
                              (date(2026, 12, 31), 2027), (date(2027, 1, 1), 2027), (date(2027, 8, 1), 2027)):
            with self.subTest(day=day):
                self.assertEqual(yearly_rates.outstanding_year(day), expected)

    def test_done_until_the_next_december(self):
        self._version(effective_from=date(2027, 1, 1), ssnit_limits_year=2027)
        for day, expected in ((date(2026, 12, 15), None), (date(2027, 1, 1), None),
                              (date(2027, 11, 30), None), (date(2027, 12, 1), 2028)):
            with self.subTest(day=day):
                self.assertEqual(yearly_rates.outstanding_year(day), expected)

    def test_staff_are_reminded_on_the_dashboard_and_the_rates_page(self):
        staff = self._staff()
        page = staff.get("/dashboard").get_data(as_text=True)
        self.assertIn("Confirm SSNIT&#39;s limits for 2027", page)
        self.assertIn('href="/statutory-rates/yearly"', page)
        self.assertIn("/statutory-rates/yearly", staff.get("/statutory-rates/").get_data(as_text=True))


class ConfirmTests(YearlyRatesTestCase):
    def test_the_same_limits_make_a_dated_copy_for_the_new_year(self):
        before = StatutoryRate.active_for(date(2026, 12, 31))
        self.assertEqual(self._staff().post("/statutory-rates/yearly", data=SAME).status_code, 302)
        after = StatutoryRate.active_for(date(2027, 1, 1))
        self.assertNotEqual(after.id, before.id)
        self.assertEqual((after.effective_from, after.ssnit_limits_year, after.bureau_id),
                         (date(2027, 1, 1), 2027, None))
        for column in StatutoryRate.__table__.columns:
            if column.name in ("id", "effective_from", "ssnit_limits_year", "notes",
                               "created_by", "created_at", "updated_at", "updated_by"):
                continue
            with self.subTest(column=column.name):
                self.assertEqual(getattr(after, column.name), getattr(before, column.name))
        self.assertIn("the same as 2026", after.notes)
        self.assertIn("14 January 2027", after.notes)
        # Last year's payroll still finds last year's rates.
        self.assertEqual(StatutoryRate.active_for(date(2026, 12, 31)).id, before.id)
        self.assertEqual(before.ssnit_limits_year, 2026)
        self.assertEqual(AuditTrail.query.filter_by(action="Yearly SSNIT limits confirmed").count(), 1)
        self.assertIsNone(yearly_rates.outstanding_year())

    def test_changed_limits_are_the_ones_used(self):
        self._staff().post("/statutory-rates/yearly", data=CHANGED)
        rate = StatutoryRate.active_for(date(2027, 6, 1))
        self.assertEqual((rate.ssnit_min_insurable, rate.ssnit_max_insurable, rate.ssnit_min_monthly_remittance),
                         (676.08, 75000.0, 91.30))
        self.assertIn("changed from 2026", rate.notes)

    def test_same_ignores_anything_left_in_the_hidden_boxes(self):
        self._staff().post("/statutory-rates/yearly", data={**CHANGED, "answer": "same"})
        self.assertEqual(StatutoryRate.active_for(date(2027, 1, 1)).ssnit_min_insurable, 587.80)

    def test_nothing_is_saved_without_an_answer_and_a_check(self):
        staff = self._staff()
        for bad in ({"answer": ""}, {"checked": ""}, {"answer": "changed", "ssnit_min_insurable": "nan"},
                    {"answer": "changed", "ssnit_min_insurable": "-5"},
                    {"answer": "changed", "ssnit_max_insurable": "600"}, {"source": "x" * 301}):
            with self.subTest(bad=bad):
                self.assertEqual(staff.post("/statutory-rates/yearly", data={**CHANGED, **bad}).status_code, 400)
        self.assertEqual(yearly_rates.outstanding_year(), 2027)

    def test_a_slipped_decimal_point_has_to_be_confirmed(self):
        staff, slip = self._staff(), {**CHANGED, "ssnit_min_insurable": "6760.80"}
        page = staff.post("/statutory-rates/yearly", data=slip)
        self.assertEqual(page.status_code, 400)
        self.assertIn("a big change for one year", page.get_data(as_text=True))
        self.assertEqual(yearly_rates.outstanding_year(), 2027)
        self.assertEqual(staff.post("/statutory-rates/yearly", data={**slip, "sure": "1"}).status_code, 302)

    def test_a_payment_left_at_last_years_figure_is_questioned(self):
        staff, left = self._staff(), {**CHANGED, "ssnit_min_monthly_remittance": "79.40"}
        page = staff.post("/statutory-rates/yearly", data=left)
        self.assertEqual(page.status_code, 400)
        self.assertIn("about GHS 91.27", page.get_data(as_text=True))
        # This year's own published figures raise no question.
        rate = StatutoryRate.active_for(date(2026, 12, 1))
        self.assertEqual(yearly_rates.doubts(rate, {n: getattr(rate, n) for n in yearly_rates.FIELDS},
                                             dict.fromkeys(yearly_rates.FIELDS, "x")), {})

    def test_a_stale_page_cannot_confirm_another_year_or_confirm_twice(self):
        staff = self._staff()
        staff.post("/statutory-rates/yearly", data={**SAME, "year": "2028"})
        self.assertEqual(yearly_rates.outstanding_year(), 2027)
        staff.post("/statutory-rates/yearly", data=SAME)
        count = StatutoryRate.query.count()
        staff.post("/statutory-rates/yearly", data=CHANGED)
        self.assertEqual(StatutoryRate.query.count(), count)

    def test_versions_already_dated_in_the_year_take_the_limits_too(self):
        early = self._version(effective_from=date(2027, 3, 1), notes="New PAYE bands")
        self._staff().post("/statutory-rates/yearly", data=CHANGED)
        for day in (date(2027, 1, 1), date(2027, 3, 1), date(2027, 12, 1)):
            rate = StatutoryRate.active_for(day)
            with self.subTest(day=day):
                self.assertEqual((rate.ssnit_limits_year, rate.ssnit_min_insurable), (2027, 676.08))
        db.session.refresh(early)
        self.assertTrue(early.notes.startswith("New PAYE bands"))

        # One that already starts on 1 January is updated, not duplicated.
        self._on(date(2027, 12, 5))
        january = self._version(effective_from=date(2028, 1, 1), ssnit_limits_year=2027)
        self._staff().post("/statutory-rates/yearly", data={**SAME, "year": "2028"})
        db.session.refresh(january)
        self.assertEqual(january.ssnit_limits_year, 2028)

    def test_a_locked_version_is_left_alone(self):
        locked = self._version(effective_from=date(2027, 1, 1))
        self._run(status=APPROVED, statutory_rate_id=locked.id)
        self._staff().post("/statutory-rates/yearly", data=SAME)
        db.session.refresh(locked)
        self.assertEqual(locked.ssnit_limits_year, 2026)
        self.assertEqual(yearly_rates.outstanding_year(), 2027)

    def test_only_payrolla_staff_can_confirm(self):
        bureau = Bureau(name="Alpha Payroll", code="ALPHA")
        db.session.add(bureau)
        db.session.flush()
        admin = User(name="A", email="a@alpha.example", role="bureau_admin", bureau_id=bureau.id)
        admin.set_password("bureau-pass-1")
        db.session.add(admin)
        db.session.commit()
        client = self._as("a@alpha.example", "bureau-pass-1")
        self.assertEqual(client.post("/statutory-rates/yearly", data=SAME).status_code, 404)
        self.assertEqual(client.post("/statutory-rates/yearly/calculate-waiting").status_code, 404)
        page = client.get("/statutory-rates/").get_data(as_text=True)
        self.assertIn("confirmed SSNIT&#39;s limits for 2027 yet", page.replace("n't", "n&#39;t").replace("SSNIT's", "SSNIT&#39;s"))
        self.assertNotIn("/statutory-rates/yearly", page)
        self.assertNotIn("Confirm SSNIT", client.get("/dashboard").get_data(as_text=True))
        self._as("admin@contoso.com").post("/statutory-rates/yearly", data=SAME)
        self.assertEqual(yearly_rates.outstanding_year(), 2027)


class WaitingRunsTests(YearlyRatesTestCase):
    def test_held_only_for_its_tax_is_worked_out_and_accepted(self):
        self._settled_client()
        run, staff = self._run(), self._staff()
        self.assertEqual(yearly_rates.waiting_runs(), [])  # nothing to do until the year is confirmed
        staff.post("/statutory-rates/yearly", data=SAME)
        page = staff.get("/statutory-rates/yearly").get_data(as_text=True)
        self.assertIn("Contoso Ltd, January 2027", page)

        staff.post("/statutory-rates/yearly/calculate-waiting")
        db.session.refresh(run)
        self.assertIsNone(run.calculation_error)
        self.assertEqual(run.status, AUTO_ACCEPTED)
        self.assertEqual(run.total_ssnit, 110.0)  # 5.5% of 2,000
        self.assertGreater(run.total_paye, 0)
        self.assertEqual(run.total_net_pay, round(2000 - run.total_ssnit - run.total_paye, 2))
        self.assertEqual(run.statutory_rate_id, StatutoryRate.active_for(date(2027, 1, 1)).id)
        self.assertEqual(yearly_rates.waiting_runs(), [])

    def test_one_held_for_another_reason_stays_held(self):
        run, staff = self._run(), self._staff()  # still in the new-client window
        staff.post("/statutory-rates/yearly", data=SAME)
        staff.post("/statutory-rates/yearly/calculate-waiting")
        db.session.refresh(run)
        self.assertEqual(run.status, HELD)
        self.assertIsNone(run.calculation_error)
        self.assertIn("always reviewed", run.risk_reasons)
        self.assertNotIn("Tax could not be worked out", run.risk_reasons)

    def test_only_runs_stopped_by_the_year_are_waiting(self):
        """Told apart by the calculator's own refusal, so take it from there."""
        stopped, other = self._run(), self._run(month="October", year=2026, basic=100.0)
        for run in (stopped, other):
            with self.assertRaises(Exception) as refused:
                recalculate_salaried_items(run, StatutoryRate.active_for(date(run.year, 10, 1)))
            run.calculation_error = _calculation_error_text(refused.exception)
        db.session.commit()
        self.assertIn("covers 2026", stopped.calculation_error)
        self.assertIn("outside the verified", other.calculation_error)

        staff = self._staff()
        staff.post("/statutory-rates/yearly", data=SAME)
        self.assertEqual([run.id for run in yearly_rates.waiting_runs()], [stopped.id])

    def test_one_that_still_fails_does_not_stop_the_others(self):
        self._settled_client()
        low, good = self._run(basic=100.0), self._run(month="February")
        released = self._run(month="March", status=PENDING_APPROVAL)
        staff = self._staff()
        staff.post("/statutory-rates/yearly", data=SAME)
        page = staff.post("/statutory-rates/yearly/calculate-waiting", follow_redirects=True).get_data(as_text=True)
        self.assertIn("1 still could not be worked out: Contoso Ltd, January 2027.", page)
        for run in (low, good, released):
            db.session.refresh(run)
        self.assertIn("outside the verified", low.calculation_error)
        # Held for what is wrong now, not for limits that are already confirmed.
        self.assertIn("outside the verified", low.risk_reasons)
        self.assertNotIn("Confirm SSNIT limits", low.risk_reasons)
        self.assertEqual(yearly_rates.waiting_runs(), [])
        self.assertEqual((low.status, low.total_net_pay), (HELD, 100.0))
        self.assertIsNone(good.calculation_error)
        self.assertEqual((released.status, released.calculation_error), (PENDING_APPROVAL, None))

    def test_other_years_and_approved_runs_are_not_touched(self):
        approved = self._run(status=APPROVED)
        later = self._run(month="January", year=2028)
        staff = self._staff()
        staff.post("/statutory-rates/yearly", data=SAME)
        staff.post("/statutory-rates/yearly/calculate-waiting")
        for run in (approved, later):
            db.session.refresh(run)
            self.assertEqual((run.calculation_error, run.total_net_pay), (ERROR, 2000.0))


if __name__ == "__main__":
    unittest.main()
