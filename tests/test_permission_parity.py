"""Phase 1, Task 1.3 — route permission and UI affordance must agree.

Before Task 1.1 the app answered "may this role do X" two different ways: a
superuser bypass in :func:`app.auth.role_required`, and the capability groups in
:mod:`app.permissions` that templates read. A superuser was therefore routinely
authorized for actions whose buttons it was never shown — Export Payroll, Wage
Rates, Raw Hours and Employee delete among them.

The bypass is gone and both superusers are members of every group instead. These
tests pin all three properties that keeps true:

  1. every guarded route is gated by a *named group*, not a literal role tuple
     (a literal cannot be read by a template, which is how the two drifted);
  2. both superusers are members of every guarded route's group, so removing the
     bypass took nobody's access away;
  3. for the affordances the audit named, what a role SEES matches what it MAY
     DO — asserted per seeded role against the rendered page.
"""

import os
import unittest

os.environ["SKIP_DOTENV"] = "true"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["SEED_DEMO_DATA"] = "true"
os.environ["PERSISTENCE_REQUIRED"] = "false"

from app import create_app, db  # noqa: E402
from app import permissions as perms  # noqa: E402
from app import seed as seed_mod  # noqa: E402
from app.models import ClientCompany, PayrollRun, User  # noqa: E402
from app.roles import TENANT_ROLES, normalise_role  # noqa: E402
from app.seed import DEMO_PASSWORD, PLATFORM_USERS  # noqa: E402

# Every capability group defined in app.permissions, by name.
GROUPS = {
    name: value
    for name, value in vars(perms).items()
    if name.endswith("_ROLES") and isinstance(value, frozenset)
}

# Operator-plane groups only: the tenant groups govern the client portal, whose
# roles are gated by tenant_role_required and never see an operator route.
TENANT_GROUP_NAMES = {"EXPENSE_ROLES", "BRANDING_ROLES", "DISTRIBUTION_SEND_ROLES", "COMPANY_TEAM_ROLES"}
OPERATOR_GROUPS = {n: g for n, g in GROUPS.items() if n not in TENANT_GROUP_NAMES}
TENANT_GROUPS = {n: g for n, g in GROUPS.items() if n in TENANT_GROUP_NAMES}

SUPERUSERS = {normalise_role(r) for r in perms.SUPERUSERS}

# The seeded tenant logins for one demo company, as (email, role). Derived from
# the seed definitions rather than hardcoded, so adding a tenant role to the demo
# roster automatically widens the parity check instead of silently escaping it.
DEMO_TENANT = "Contoso Ltd"


def _tenant_logins(company_name=DEMO_TENANT):
    spec = next(s for s in seed_mod.DEMO_COMPANIES if s["name"] == company_name)
    domain = seed_mod.company_domain(spec)
    return [
        (f"{local}@{domain}", role)
        for local, _title, role in seed_mod.TENANT_USER_TEMPLATE
    ]


class _StubRun:
    """Minimal stand-in for the status half of a lifecycle predicate — Draft is
    the most permissive status, so a False here is about the role, not timing."""

    status = "Draft"


class GuardShapeTests(unittest.TestCase):
    """Structural parity — asserted against the route table, no HTTP needed."""

    def setUp(self):
        self.app = create_app()
        self.ctx = self.app.app_context()
        self.ctx.push()

    def tearDown(self):
        self.ctx.pop()

    def _guarded_views(self):
        """(endpoint, required_roles) for every route behind role_required."""
        out = []
        for endpoint, view in self.app.view_functions.items():
            roles = getattr(view, "_required_roles", None)
            if roles is not None:
                out.append((endpoint, roles))
        return out

    def test_there_are_guarded_routes_to_check(self):
        # Guards against this whole file silently passing on an empty set.
        self.assertGreater(len(self._guarded_views()), 30)

    def test_every_guard_is_a_named_capability_group(self):
        """A literal role tuple in a decorator is invisible to templates, so it
        is how route access and the UI drift apart. Every guard must name a
        group in app.permissions instead."""
        known = set(OPERATOR_GROUPS.values())
        offenders = [
            (endpoint, sorted(roles))
            for endpoint, roles in self._guarded_views()
            if roles not in known
        ]
        self.assertEqual(
            offenders,
            [],
            "these routes are gated by an ad-hoc role set rather than a named "
            "group in app.permissions — a template cannot read it:\n"
            + "\n".join(f"  {e}: {r}" for e, r in offenders),
        )

    # The three preparation capabilities md is deliberately NOT granted. The old
    # bypass let md reach these routes while the templates refused to show it the
    # buttons; retiring the bypass resolves that in the templates' favour, because
    # an approver that can also prepare and edit the figures it signs off is
    # maker-checker collapsed into one role.
    MD_EXCLUDED_GROUPS = {
        perms.CALCULATE_ROLES,
        perms.EDIT_FIGURES_ROLES,
        perms.SUBMIT_APPROVAL_ROLES,
    }

    def test_payrolla_admin_reaches_every_guarded_route(self):
        """Full operator access — membership must have replaced the bypass
        exactly, or payrolla_admin silently lost access."""
        for endpoint, roles in self._guarded_views():
            self.assertIn(
                normalise_role("payrolla_admin"),
                roles,
                f"payrolla_admin no longer reaches {endpoint} — removing the "
                "role_required bypass cost it access",
            )

    def test_md_reaches_every_guarded_route_except_the_preparation_ones(self):
        md = normalise_role("md")
        for endpoint, roles in self._guarded_views():
            if roles in self.MD_EXCLUDED_GROUPS:
                self.assertNotIn(
                    md,
                    roles,
                    f"{endpoint} would let md prepare or alter figures it also "
                    "approves — maker-checker must stay split",
                )
            else:
                self.assertIn(
                    md,
                    roles,
                    f"md no longer reaches {endpoint} — removing the bypass "
                    "cost it access it was meant to keep",
                )

    def test_md_cannot_prepare_what_it_approves(self):
        """Stated as a property, not a route list: md approves, so it must not
        also submit, calculate or edit figures."""
        self.assertTrue(perms.can_approve_run.__name__)  # sanity: module imported
        for predicate in (
            perms.can_calculate_run,
            perms.can_submit_run_for_approval,
        ):
            self.assertFalse(
                predicate("md", _StubRun()),
                f"md must not pass {predicate.__name__}",
            )
        self.assertFalse(perms.can_edit_run_figures("md"))

    def test_no_operator_group_is_empty(self):
        for name, group in OPERATOR_GROUPS.items():
            self.assertTrue(group, f"{name} is empty")


class AffordanceParityTests(unittest.TestCase):
    """What a role sees on the page must match what its routes permit.

    Each case pairs a capability predicate with the visible affordance it gates.
    Asserted for every seeded platform role, so a template conditional that
    drifts from its route guard fails here loudly.
    """

    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.run = (
            PayrollRun.query.filter_by(status="Approved").first()
            or PayrollRun.query.first()
        )
        self.assertIsNotNone(self.run, "seed data must contain a payroll run")

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def _login(self, email):
        resp = self.client.post(
            "/login", data={"email": email, "password": DEMO_PASSWORD}
        )
        self.assertEqual(resp.status_code, 302, f"could not sign in as {email}")

    def _logout(self):
        self.client.get("/logout")

    def _payroll_detail(self):
        return self.client.get(f"/payroll/runs/{self.run.id}").get_data(as_text=True)

    def _run_reports(self):
        """Phase 5, Task 5.3 moved the exports off the run page onto a Reports
        page of their own. The affordance being guarded here is unchanged — the
        four export routes reachable by anyone `can_operate_payroll` — so the
        check follows them rather than being deleted with the buttons."""
        return self.client.get(
            f"/payroll/runs/{self.run.id}/reports"
        ).get_data(as_text=True)

    def _export_markers(self):
        base = f"/payroll/runs/{self.run.id}"
        return (
            f'href="{base}/export"',
            f'href="{base}/export/bank-listing"',
            f'href="{base}/export/wages-sheet"',
            f'href="{base}/export/gra-paye"',
            f'href="{base}/export/ssnit"',
            f'href="{base}/export/tier-2"',
        )

    def test_payroll_detail_affordances_match_capabilities(self):
        """The exports and raw-hours controls the audit found missing for
        payrolla_admin and md, checked for every seeded role."""
        # Matched on the href, not the button text: an affordance is the route it
        # reaches, and a copy change (Phase 4 relabelled these to sentence case)
        # must not read as a permission regression. The closing quote matters —
        # ".../export" is a prefix of ".../export/bank-listing".
        cases = [
            (marker, perms.can_operate_payroll)
            for marker in self._export_markers()
        ]
        reports_link = f"/payroll/runs/{self.run.id}/reports"
        for _name, email, role in PLATFORM_USERS:
            with self.subTest(role=role):
                self._login(email)
                # The run page must still route there — an export nobody can
                # navigate to is the same regression as an export nobody can see.
                self.assertEqual(
                    reports_link in self._payroll_detail(),
                    perms.can_operate_payroll(role),
                    f"{role}: Reports link visibility disagrees with "
                    "can_operate_payroll",
                )
                if not perms.can_operate_payroll(role):
                    self._logout()
                    continue
                body = self._run_reports()
                for marker, predicate in cases:
                    self.assertEqual(
                        marker in body,
                        predicate(role),
                        f"{role}: '{marker}' visibility disagrees with its "
                        "capability predicate",
                    )
                self._logout()

    def test_superusers_see_the_exports_they_may_run(self):
        """The specific regression the audit reported: authorized by route,
        shown no UI."""
        for email, role in (
            ("operator@payrolla.com", "payrolla_admin"),
            ("director@payrolla.com", "md"),
        ):
            with self.subTest(role=role):
                self.assertTrue(perms.can_operate_payroll(role))
                self._login(email)
                body = self._run_reports()
                for marker in self._export_markers():
                    self.assertIn(marker, body, f"{role} cannot see {marker}")
                self._logout()

    def test_roster_delete_affordance_matches_capability(self):
        company_id = self.run.client_company_id
        roster_url = f"/employees/clients/{company_id}/roster"
        # The affordance is the POST target of the delete form in
        # employees/_roster_body.html, which the roster page includes.
        delete_marker = f"/employees/clients/{company_id}/delete/"
        for _name, email, role in PLATFORM_USERS:
            with self.subTest(role=role):
                self._login(email)
                resp = self.client.get(roster_url)
                body = resp.get_data(as_text=True)
                # A role without roster access is redirected away, which is
                # itself consistent with can_maintain_roster being False.
                self.assertEqual(
                    resp.status_code == 200,
                    perms.can_maintain_roster(role),
                    f"{role}: roster access disagrees with can_maintain_roster",
                )
                if perms.can_maintain_roster(role):
                    self.assertEqual(
                        delete_marker in body,
                        perms.can_delete_employee(role),
                        f"{role}: employee-delete affordance disagrees with "
                        "can_delete_employee",
                    )
                self._logout()


class TenantGuardShapeTests(unittest.TestCase):
    """The same anti-drift property, on the client plane.

    Until F11 this file checked the operator plane only, and the tenant plane
    had no equivalent pin — which is how the distribute page came to answer "may
    this role send payslips" with an inline
    ``(current_user.role or "").strip().lower() == CLIENT_ADMIN`` literal in the
    route, duplicated across two render paths, while the routes it gated used
    ``@tenant_role_required(CLIENT_ADMIN)``. Two vocabularies, one question.

    ``tenant_role_required`` now publishes ``_required_tenant_roles`` (mirroring
    ``role_required._required_roles``), so tenant guards are introspectable here.
    It is a separate attribute on purpose: the planes have different group
    vocabularies and must never be checked against each other's.
    """

    def setUp(self):
        self.app = create_app()
        self.ctx = self.app.app_context()
        self.ctx.push()

    def tearDown(self):
        self.ctx.pop()

    def _tenant_guarded_views(self):
        """(endpoint, required_roles) for every route behind tenant_role_required."""
        return [
            (endpoint, roles)
            for endpoint, view in self.app.view_functions.items()
            if (roles := getattr(view, "_required_tenant_roles", None)) is not None
        ]

    def test_there_are_tenant_guarded_routes_to_check(self):
        # Guards against this class silently passing on an empty set — the exact
        # failure mode that let the tenant plane go unchecked in the first place.
        self.assertGreater(len(self._tenant_guarded_views()), 5)

    def test_every_tenant_guard_is_a_named_capability_group(self):
        """A literal role tuple in a tenant decorator is just as invisible to a
        template as an operator one."""
        known = set(TENANT_GROUPS.values())
        offenders = [
            (endpoint, sorted(roles))
            for endpoint, roles in self._tenant_guarded_views()
            if roles not in known
        ]
        self.assertEqual(
            offenders,
            [],
            "these client-plane routes are gated by an ad-hoc role set rather "
            "than a named group in app.permissions:\n"
            + "\n".join(f"  {e}: {r}" for e, r in offenders),
        )

    def test_no_tenant_group_is_empty(self):
        for name, group in TENANT_GROUPS.items():
            self.assertTrue(group, f"{name} is empty")

    def test_tenant_groups_contain_only_tenant_roles(self):
        """An operator role in a tenant group would be a plane leak in the one
        direction the plane check cannot catch: tenant_role_required compares the
        role string, so an operator role listed here would pass it."""
        for name, group in TENANT_GROUPS.items():
            stray = sorted(set(group) - set(TENANT_ROLES))
            self.assertEqual(
                stray, [], f"{name} contains non-tenant role(s): {stray}"
            )

    def test_send_routes_agree_with_can_send_payslips(self):
        """F11's pin: the three client_admin-only distribution routes and the
        predicate that gates their button must answer identically for every
        tenant role."""
        for endpoint in (
            "client.distribute_send",
            "client.distribute_resend",
            "client.distribute_cancel",
        ):
            guard = getattr(
                self.app.view_functions[endpoint], "_required_tenant_roles", None
            )
            self.assertIsNotNone(guard, f"{endpoint} is not tenant-guarded")
            self.assertEqual(
                guard,
                perms.DISTRIBUTION_SEND_ROLES,
                f"{endpoint} no longer matches DISTRIBUTION_SEND_ROLES",
            )
            for role in TENANT_ROLES:
                self.assertEqual(
                    normalise_role(role) in guard,
                    perms.can_send_payslips(role),
                    f"{endpoint}: route access for {role} disagrees with "
                    "can_send_payslips",
                )


class TenantAffordanceParityTests(unittest.TestCase):
    """What a tenant role SEES on the distribute page must match what its routes
    permit — the client-plane half of AffordanceParityTests."""

    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()
        company = ClientCompany.query.filter_by(name=DEMO_TENANT).first()
        self.assertIsNotNone(company, "seed data must contain the demo tenant")
        self.run = PayrollRun.query.filter_by(
            client_company_id=company.id, status="Approved"
        ).first()
        self.assertIsNotNone(
            self.run,
            "the parity check needs an Approved (sendable) run — a run that "
            "cannot be sent hides the send affordance for everyone, which would "
            "make this test pass vacuously",
        )

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def _login(self, email):
        resp = self.client.post(
            "/login", data={"email": email, "password": DEMO_PASSWORD}
        )
        self.assertEqual(resp.status_code, 302, f"could not sign in as {email}")

    def _logout(self):
        self.client.get("/logout")

    def test_send_affordance_matches_can_send_payslips(self):
        """Matched on the form's POST target, not its label: an affordance is the
        route it reaches, so a copy change must not read as a permission change."""
        send_marker = f'action="/company/runs/{self.run.id}/distribute/send"'
        for email, role in _tenant_logins():
            with self.subTest(role=role, email=email):
                self._login(email)
                body = self.client.get(
                    f"/company/runs/{self.run.id}/distribute"
                ).get_data(as_text=True)
                self.assertEqual(
                    send_marker in body,
                    perms.can_send_payslips(role),
                    f"{role}: send-payslips affordance disagrees with "
                    "can_send_payslips",
                )
                self._logout()

    def test_preparer_is_told_why_rather_than_shown_nothing(self):
        """The role that may not send still reaches the page (download stays
        available) and is given the reason — a blank card would read as a bug."""
        preparer = next(
            email for email, role in _tenant_logins()
            if not perms.can_send_payslips(role)
        )
        self._login(preparer)
        resp = self.client.get(f"/company/runs/{self.run.id}/distribute")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("limited to a company administrator", body)
        self.assertIn(
            f"/company/runs/{self.run.id}/payslips.zip", body,
            "the preparer must keep the download route it is still allowed",
        )
        self._logout()


if __name__ == "__main__":
    unittest.main()
