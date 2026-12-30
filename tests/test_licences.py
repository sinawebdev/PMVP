"""Customer licences: where one stands on a given day, who may see or change it,
and how customers come to hold one."""

import importlib.util
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

os.environ["SKIP_DOTENV"] = "true"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["SEED_DEMO_DATA"] = "true"
os.environ["PERSISTENCE_REQUIRED"] = "false"

import sqlalchemy as sa  # noqa: E402

from app import create_app, db  # noqa: E402
from app import licence_records as lic  # noqa: E402
from app.models import AccessRequest, AuditTrail, Bureau, ClientCompany, Employee, User  # noqa: E402
from app.plans import FEATURES, PLANS  # noqa: E402
from app.roles import BUREAU_ADMIN, BUREAU_OFFICER  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "licence-pass-1"
END = date(2027, 3, 31)


def _licence(starts=date(2026, 12, 30), ends=END, kind="paid", ident=1, **extra):
    return lic.Licence(id=ident, plan="professional", kind=kind, employee_limit=100,
                       starts_on=starts, ends_on=ends, **extra)


class StandingTests(unittest.TestCase):
    def _state(self, day, *rows):
        return lic.standing(rows, day).state

    def test_every_state_at_its_boundary_days(self):
        row = _licence()
        for day, state in (
            (date(2026, 12, 29), lic.UPCOMING),
            (date(2026, 12, 30), lic.ACTIVE),
            (date(2027, 2, 28), lic.ACTIVE),   # 31 days left
            (date(2027, 3, 1), lic.ENDING),    # 30 days left
            (END, lic.ENDING),                 # the last day is still covered
            (date(2027, 4, 1), lic.GRACE),
            (date(2027, 4, 14), lic.GRACE),    # day 14 of 14
            (date(2027, 4, 15), lic.ENDED),
        ):
            with self.subTest(day=day):
                self.assertEqual(self._state(day, row), state)
        self.assertEqual(lic.standing([row], END).grace_ends_on, date(2027, 4, 14))
        self.assertEqual(self._state(END), lic.NONE)
        self.assertEqual(self._state(date(2027, 1, 5), _licence(kind="trial")), lic.TRIAL)

    def test_a_renewal_that_follows_on_carries_the_end_forward(self):
        renewed = _licence(date(2027, 4, 1), date(2028, 3, 31), ident=2)
        now = lic.standing([renewed, _licence()], END)
        self.assertEqual((now.state, now.ends_on, now.licence.id), (lic.ACTIVE, date(2028, 3, 31), 1))
        self.assertEqual(lic.standing([renewed, _licence()], date(2027, 4, 1)).licence.id, 2)
        # One that starts after a gap does not hide the gap.
        later = _licence(date(2027, 5, 1), date(2028, 4, 30), ident=2)
        self.assertEqual(self._state(date(2027, 4, 20), _licence(), later), lic.ENDED)

    def test_suspension_wins_over_the_dates(self):
        self.assertEqual(self._state(date(2027, 1, 5), _licence(suspended_at=date(2027, 1, 4))), lic.SUSPENDED)

    def test_every_plan_names_real_features_and_each_adds_to_the_last(self):
        plans = list(PLANS.values())
        for plan in plans:
            self.assertLessEqual(set(plan.features), set(FEATURES))
        for smaller, larger in zip(plans, plans[1:]):
            self.assertLess(set(smaller.features), set(larger.features))


class LicencePagesTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, TRIAL_OFFER_ENDS="2999-03-31")
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.contoso = ClientCompany.query.filter_by(company_code="CONTOSO").one()
        self.other = ClientCompany.query.filter(ClientCompany.id != self.contoso.id).first()
        self.bureau = Bureau(name="Alpha Payroll Services", code="ALPHA", contact_email="a@alpha.example")
        db.session.add(self.bureau)
        db.session.flush()
        for number in (1, 2):
            company = ClientCompany(name=f"Alpha Client {number}", bureau_id=self.bureau.id)
            db.session.add(company)
            db.session.flush()
            db.session.add(Employee(staff_id=f"A{number}", full_name=f"Worker {number}",
                                    client_company_id=company.id, status="Active"))
            db.session.add(Employee(staff_id=f"L{number}", full_name=f"Leaver {number}",
                                    client_company_id=company.id, status="Inactive"))
        for email, role in (("admin@alpha.example", BUREAU_ADMIN), ("officer@alpha.example", BUREAU_OFFICER)):
            user = User(name=email, email=email, role=role, bureau_id=self.bureau.id)
            user.set_password(PASSWORD)
            db.session.add(user)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def _as(self, email, password="password123"):
        # The test's app context outlives a request, so drop the login cached on it.
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        self.assertEqual(client.post("/login", data={"email": email, "password": password}).status_code, 302)
        return client

    def _staff(self):
        return self._as("admin@payrolla.com")

    def _give(self, org, **terms):
        values = dict(plan="professional", kind="paid", employee_limit=100,
                      starts_on=date.today() - timedelta(days=300), ends_on=date.today() + timedelta(days=65))
        values.update(terms)
        row = lic.Licence(**values, **lic.Customer(org).columns)
        db.session.add(row)
        db.session.commit()
        return row

    FORM = {"plan": "professional", "kind": "paid", "employee_limit": "100", "starts_on": "2027-04-01",
            "ends_on": "2028-03-31", "amount": "1,200.50", "notes": "Agreed by phone"}

    # --- staff ----------------------------------------------------------------------
    def test_the_list_has_every_customer_and_puts_trouble_first(self):
        self._give(self.contoso)
        self._give(self.bureau, ends_on=date.today() - timedelta(days=40), employee_limit=1)
        rows = lic.all_customers()
        names = [row.customer.name for row in rows]
        self.assertEqual(names[0], self.bureau.name)
        self.assertEqual(rows[0].employees, 2)  # active staff, across both companies
        self.assertTrue(rows[0].over_limit)
        self.assertEqual(names[-1], self.contoso.name)
        self.assertNotIn("Alpha Client 1", names)  # covered by its bureau
        html = self._staff().get("/licences").get_data(as_text=True)
        for text in (self.bureau.name, "Ended", "No licence", "Over"):
            self.assertIn(text, html)

    def test_adding_renewing_and_correcting_a_licence(self):
        staff, key = self._staff(), f"company-{self.contoso.id}"
        self.assertIn("Add licence", staff.get(f"/licences/{key}").get_data(as_text=True))
        self.assertEqual(staff.post(f"/licences/{key}/new", data=self.FORM).status_code, 302)
        row = lic.Licence.query.one()
        self.assertEqual((row.client_company_id, row.bureau_id, row.plan, row.amount, row.ends_on),
                         (self.contoso.id, None, "professional", 1200.5, date(2028, 3, 31)))
        # The next one is offered on the same terms, from the day after.
        form = staff.get(f"/licences/{key}/new").get_data(as_text=True)
        self.assertIn('value="2028-04-01"', form)
        self.assertIn('value="2029-03-31"', form)
        self.assertIn('value="1200.50"', form)

        staff.post(f"/licences/{row.id}/edit", data=dict(self.FORM, employee_limit="250", amount=""))
        db.session.refresh(row)
        self.assertEqual((row.employee_limit, row.amount), (250, None))
        actions = [a.action for a in AuditTrail.query.filter(AuditTrail.action.like("Licence%"))]
        self.assertEqual(actions, ["Licence added", "Licence changed"])

    def test_bad_terms_are_refused_and_what_was_typed_is_kept(self):
        staff = self._staff()
        for field, bad in (("plan", "gold"), ("kind", ""), ("employee_limit", "0"), ("employee_limit", "ten"),
                           ("starts_on", "soon"), ("ends_on", "2027-04-01"), ("amount", "nan"),
                           ("amount", "inf"), ("amount", "-5")):
            with self.subTest(field=field, bad=bad):
                html = staff.post(f"/licences/bureau-{self.bureau.id}/new",
                                  data=dict(self.FORM, **{field: bad})).get_data(as_text=True)
                self.assertIn(f'id="{field}-error"', html)
                self.assertIn("Agreed by phone", html)
        self.assertEqual(lic.Licence.query.count(), 0)

    def test_payments_add_up_and_a_mistake_can_be_taken_back(self):
        row, staff = self._give(self.contoso, amount=1200.0), self._staff()
        good = {"amount": "400", "method": "momo", "reference": "MM-1", "received_on": date.today().isoformat()}
        for _ in range(2):
            staff.post(f"/licences/{row.id}/payments", data=good)
        db.session.refresh(row)
        self.assertEqual((row.paid, row.balance), (800.0, 400.0))
        staff.post(f"/licences/payments/{row.payments[0].id}/remove")
        db.session.refresh(row)
        self.assertEqual(row.balance, 800.0)
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        for field, bad in (("amount", "0"), ("method", "barter"), ("received_on", tomorrow)):
            staff.post(f"/licences/{row.id}/payments", data=dict(good, **{field: bad}))
        self.assertEqual(lic.LicencePayment.query.count(), 1)

    def test_suspending_and_ending_the_suspension(self):
        row, staff = self._give(self.contoso), self._staff()
        staff.post(f"/licences/{row.id}/suspend", data={"reason": "Unpaid"})
        self.assertEqual(lic.Customer(self.contoso).standing().state, lic.SUSPENDED)
        self.assertIn("Unpaid", staff.get(f"/licences/company-{self.contoso.id}").get_data(as_text=True))
        staff.post(f"/licences/{row.id}/resume")
        self.assertEqual(lic.Customer(self.contoso).standing().state, lic.ACTIVE)

    def test_only_payrolla_staff_reach_the_licence_records(self):
        row = self._give(self.contoso)
        for email, password in (("admin@alpha.example", PASSWORD), ("admin@contoso.com", "password123")):
            client = self._as(email, password)
            for path in ("/licences", f"/licences/company-{self.contoso.id}", f"/licences/{row.id}/edit"):
                with self.subTest(email=email, path=path):
                    self.assertNotEqual(client.get(path).status_code, 200)
            client.post(f"/licences/{row.id}/suspend")
            client.post(f"/licences/{row.id}/payments",
                        data={"amount": "1", "method": "cash", "received_on": date.today().isoformat()})
        db.session.refresh(row)
        self.assertIsNone(row.suspended_at)
        self.assertEqual(row.payments, [])

    def test_a_company_run_by_a_bureau_and_the_demo_hold_no_licence(self):
        run = ClientCompany.query.filter_by(name="Alpha Client 1").one()
        demo = Bureau(name="Demo Bureau X", code="DEMOX", is_demo=True)
        db.session.add(demo)
        db.session.commit()
        staff = self._staff()
        for key in (f"company-{run.id}", f"bureau-{demo.id}", "company-999999", "company-", "user-1"):
            with self.subTest(key=key):
                self.assertEqual(staff.get(f"/licences/{key}").status_code, 404)

    # --- the customer's own view ------------------------------------------------------
    def test_a_customer_sees_their_own_plan_and_no_one_elses(self):
        self._give(self.contoso, plan="starter", employee_limit=33, notes="Slow payer", amount=777.0)
        self._give(self.other, plan="enterprise", employee_limit=444)
        self._give(self.bureau, plan="bureau", employee_limit=55)
        html = self._as("admin@contoso.com").get("/company/plan").get_data(as_text=True)
        self.assertIn("Starter", html)
        self.assertIn("of 33", html)
        for private in ("444", "of 55", "Slow payer", "777"):
            self.assertNotIn(private, html)
        html = self._as("admin@alpha.example", PASSWORD).get("/plan").get_data(as_text=True)
        self.assertIn("2 of 55", html)
        self.assertNotIn("of 33", html)

    def test_a_company_run_by_a_bureau_is_told_so_and_not_the_terms(self):
        row = self._give(self.bureau, employee_limit=5555, ends_on=date.today() + timedelta(days=3))
        self.contoso.bureau_id = self.bureau.id
        db.session.commit()
        html = self._as("admin@contoso.com").get("/company/plan").get_data(as_text=True)
        self.assertIn("Alpha Payroll Services runs your payroll", html)
        for private in ("5555", "5,555", f"{row.ends_on:%B %Y}", "See your plan"):
            self.assertNotIn(private, html)

    def test_the_notice_reaches_administrators_only_and_only_when_due(self):
        row = self._give(self.bureau)
        admin, officer = self._as("admin@alpha.example", PASSWORD), self._as("officer@alpha.example", PASSWORD)

        def seen(client):
            from flask import g

            g.pop("_login_user", None)
            return "See your plan" in client.get("/dashboard").get_data(as_text=True)

        self.assertFalse(seen(admin))
        for days, urgent in ((10, False), (-3, True), (-60, True)):
            row.ends_on = date.today() + timedelta(days=days)
            db.session.commit()
            with self.subTest(days=days):
                self.assertTrue(seen(admin))
                self.assertFalse(seen(officer))
                user = User.query.filter_by(email="admin@alpha.example").one()
                self.assertEqual(lic.notice_for(user)["urgent"], urgent)
        self.assertFalse(seen(self._staff()))

    def test_an_ended_licence_blocks_nothing_yet(self):
        self._give(self.contoso, ends_on=date.today() - timedelta(days=90))
        client = self._as("admin@contoso.com")
        for path in ("/company", "/company/runs", "/company/runs/upload", "/company/employees/add"):
            with self.subTest(path=path):
                self.assertEqual(client.get(path).status_code, 200)

    # --- how customers come to hold one -------------------------------------------------
    def test_new_customers_start_on_the_trial(self):
        staff = self._staff()
        staff.post("/clients/add", data={"name": "Delta Foods Ltd", "company_code": "DELTA", "status": "Active",
                                         "email": "ops@delta.example", "contact_person": "Efua"})
        company = ClientCompany.query.filter_by(company_code="DELTA").one()
        row = lic.Licence.query.filter_by(client_company_id=company.id).one()
        self.assertEqual((row.kind, row.plan, row.ends_on), ("trial", "enterprise", date(2999, 3, 31)))

        for path, plan in (("approve-own-payroll", "enterprise"), ("approve-bureau", "bureau")):
            entry = AccessRequest(company_name=f"New {plan} Ltd", contact_name="Kofi Asante",
                                  email=f"kofi@{plan}.example", interest="web", status="new")
            db.session.add(entry)
            db.session.commit()
            with mock.patch("app.invites.get_sender"):
                staff.post(f"/clients/requests/{entry.id}/{path}")
            bureau = Bureau.query.filter_by(name=f"New {plan} Ltd").one()
            with self.subTest(path=path):
                self.assertEqual(lic.Licence.query.filter_by(bureau_id=bureau.id).one().plan, plan)

    def test_no_trial_once_the_offer_has_ended_and_none_twice(self):
        self.app.config["TRIAL_OFFER_ENDS"] = "2000-01-01"
        self.assertIsNone(lic.start_trial(self.contoso, "enterprise"))
        self.app.config["TRIAL_OFFER_ENDS"] = "2999-03-31"
        self.assertIsNotNone(lic.start_trial(self.contoso, "enterprise"))
        db.session.commit()
        self.assertIsNone(lic.start_trial(self.contoso, "enterprise"))

    def test_a_company_that_becomes_a_bureau_keeps_its_licence(self):
        row = self._give(self.contoso)
        self._staff().post(f"/clients/{self.contoso.id}/make-bureau")
        db.session.refresh(row)
        db.session.refresh(self.contoso)
        self.assertIsNotNone(self.contoso.bureau_id)
        self.assertEqual((row.client_company_id, row.bureau_id), (None, self.contoso.bureau_id))

    def test_deleting_a_company_takes_its_licence_with_it(self):
        from app.tenant_purge import purge_client_company

        row = self._give(self.contoso)
        db.session.add(lic.LicencePayment(licence=row, amount=5.0, method="cash", received_on=date.today()))
        db.session.commit()
        purge_client_company(self.contoso)
        db.session.commit()
        self.assertEqual((lic.Licence.query.count(), lic.LicencePayment.query.count()), (0, 0))


class DesktopTests(unittest.TestCase):
    def test_the_screens_are_not_there_on_a_desktop_install(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {
            "APP_ENV": "desktop", "PAYROLLA_INSTANCE_PATH": folder, "EXPORT_FOLDER": folder,
            "SECRET_KEY": "a" * 48, "PAYSLIP_TOKEN_KEY": "b" * 48, "AUTO_INIT_DB": "false",
            "SEED_DEMO_DATA": "false", "DATABASE_URL": "sqlite:///:memory:",
        }):
            app = create_app()
            self.assertTrue(app.config["IS_DESKTOP"])
            self.assertNotIn("plans", app.blueprints)


class ExistingCustomersMigrationTests(unittest.TestCase):
    def test_existing_customers_are_covered_and_the_demo_is_not(self):
        from flask_migrate import upgrade

        migrations = str(ROOT / "migrations")
        spec = importlib.util.spec_from_file_location(
            "m", ROOT / "migrations/versions/e2a2026b1230_licence_records.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {
            "APP_ENV": "development", "FLASK_ENV": "development", "AUTO_INIT_DB": "false",
            "DISTRIBUTION_WORKER_INLINE": "false", "PAYROLLA_INSTANCE_PATH": folder,
            "DATABASE_URL": "sqlite:///:memory:",
        }):
            app = create_app()
            with app.app_context():
                upgrade(directory=migrations, revision="e1a2026b1230")
                add = db.session.execute
                for ident, name, demo in ((1, "Self Run", 0), (2, "Real Bureau", 0), (3, "Demo", 1)):
                    add(sa.text("insert into bureau (id,name,code,status,is_demo) values (:i,:n,:n,'Active',:d)"),
                        {"i": ident, "n": name, "d": demo})
                for ident, bureau, home, demo in ((1, 1, 1, 0), (2, 2, 1, 0), (3, 2, 0, 0),
                                                  (4, 3, 0, 1), (5, None, 0, 0)):
                    add(sa.text("insert into client_company (id,name,status,bureau_id,bureau_home,is_demo) "
                                "values (:i,:n,'Active',:b,:h,:d)"),
                        {"i": ident, "n": f"C{ident}", "b": bureau, "h": home, "d": demo})
                db.session.commit()
                upgrade(directory=migrations)
                rows = {(r.bureau_id, r.client_company_id): r for r in lic.Licence.query}
                if date.today() >= module.COVERED_UNTIL:
                    self.assertEqual(rows, {})
                    return
                self.assertEqual({key: row.plan for key, row in rows.items()},
                                 {(1, None): "enterprise", (2, None): "bureau", (None, 5): "enterprise"})
                self.assertEqual({(r.kind, r.ends_on, r.employee_limit) for r in rows.values()},
                                 {("complimentary", END, 500)})


if __name__ == "__main__":
    unittest.main()
