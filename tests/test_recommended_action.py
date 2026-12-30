"""Phase 2, Task 2.4 — the backend can name the ONE next step for a run.

The existing status groups (PENDING/SENDABLE/DELETABLE) only answer "is this
allowed", which is why a Draft run legitimately offers Calculate, Submit,
Approve, Reject and Delete simultaneously. recommended_action_for() answers the
other question — what actually moves this run forward — and every "one
recommended action" surface in later phases reads it.

Also pins the approval gate: an empty run is not approvable by anybody.
"""

import unittest

from app.payroll_status import (
    ACTION_APPROVE,
    ACTION_AWAIT_RISK,
    ACTION_CALCULATE,
    ACTION_DISTRIBUTE,
    ACTION_FIX_IMPORT,
    ACTION_MARK_PROCESSED,
    ACTION_RESOLVE_REJECTION,
    ACTION_REVIEW_HOLD,
    ACTION_SUBMIT,
    APPROVED,
    AUTO_ACCEPTED,
    DRAFT,
    HELD,
    PENDING_APPROVAL,
    PROCESSED,
    REJECTED,
    SUBMITTED,
    recommended_action_for,
    run_progress,
)
from app.permissions import APPROVAL_ROLES, can_approve_run


class _Run:
    """Stand-in carrying only the columns the predicate reads."""

    def __init__(self, status, workers=5, net=1000.0, risk_status=None, calculation_error=None):
        self.status = status
        self.total_workers = workers
        self.total_net_pay = net
        self.risk_status = risk_status
        self.calculation_error = calculation_error


class RecommendedActionTests(unittest.TestCase):
    def _key(self, run, **kw):
        action = recommended_action_for(run, **kw)
        return action["key"] if action else None

    def test_every_lifecycle_state_has_an_answer(self):
        """No status may fall through to an accidental None — a screen with no
        recommended action and no reason is exactly the ambiguity being removed."""
        terminal = {(PROCESSED, True)}
        for status in (
            DRAFT,
            SUBMITTED,
            HELD,
            AUTO_ACCEPTED,
            PENDING_APPROVAL,
            APPROVED,
            PROCESSED,
            REJECTED,
        ):
            for distributed in (False, True):
                with self.subTest(status=status, distributed=distributed):
                    action = recommended_action_for(_Run(status), distributed=distributed)
                    if (status, distributed) in terminal:
                        self.assertIsNone(action)
                    else:
                        self.assertIsNotNone(action)
                        self.assertTrue(action["label"])
                        self.assertTrue(action["why"])

    def test_draft_progression(self):
        self.assertEqual(
            self._key(_Run(DRAFT, workers=0, net=0)), ACTION_FIX_IMPORT
        )
        self.assertEqual(self._key(_Run(DRAFT, workers=5, net=0)), ACTION_CALCULATE)
        self.assertEqual(self._key(_Run(DRAFT, workers=5, net=1000)), ACTION_SUBMIT)

    def test_review_and_approval_states(self):
        self.assertEqual(self._key(_Run(SUBMITTED)), ACTION_AWAIT_RISK)
        self.assertEqual(self._key(_Run(HELD)), ACTION_REVIEW_HOLD)
        self.assertEqual(self._key(_Run(AUTO_ACCEPTED)), ACTION_APPROVE)
        self.assertEqual(self._key(_Run(PENDING_APPROVAL)), ACTION_APPROVE)

    def test_closing_and_distribution(self):
        self.assertEqual(self._key(_Run(APPROVED)), ACTION_MARK_PROCESSED)
        self.assertEqual(self._key(_Run(PROCESSED)), ACTION_DISTRIBUTE)
        self.assertIsNone(self._key(_Run(PROCESSED), distributed=True))

    def test_rejected_run_points_at_resolution(self):
        self.assertEqual(self._key(_Run(REJECTED)), ACTION_RESOLVE_REJECTION)

    def test_exactly_one_action_is_returned(self):
        """The whole point: one next step, not a menu."""
        action = recommended_action_for(_Run(PENDING_APPROVAL))
        self.assertIsInstance(action, dict)
        self.assertEqual(set(action), {"key", "label", "why"})

    def test_it_is_role_blind(self):
        """The recommendation describes the run, not the viewer — permission
        filtering is the caller's job, kept deliberately separate."""
        import inspect

        params = inspect.signature(recommended_action_for).parameters
        self.assertNotIn("role", params)


class RecommendedApproveIsPossibleTests(unittest.TestCase):
    """The run page prints the recommendation and, separately, the buttons the
    role may use. An accepted run once said "Approve" with no Approve button."""

    STATUSES = (
        DRAFT, SUBMITTED, HELD, AUTO_ACCEPTED, PENDING_APPROVAL, APPROVED, PROCESSED, REJECTED,
    )

    def test_approve_is_only_recommended_when_an_approver_can_do_it(self):
        recommended = 0
        for status in self.STATUSES:
            for error in (None, "Confirm SSNIT limits."):
                for risk_status in (None, "held", "accepted", "released"):
                    run = _Run(status, risk_status=risk_status, calculation_error=error)
                    action = recommended_action_for(run)
                    if action is None or action["key"] != ACTION_APPROVE:
                        continue
                    recommended += 1
                    for role in APPROVAL_ROLES:
                        with self.subTest(status=status, error=error, role=role):
                            self.assertTrue(can_approve_run(role, run))
        self.assertGreater(recommended, 0)


class UncalculatedRunTests(unittest.TestCase):
    """A run whose tax could not be worked out still shows the uploaded figures."""

    ERROR = "Confirm SSNIT limits for this payroll year."

    def test_not_approvable_until_a_hold_is_released(self):
        for status in (DRAFT, PENDING_APPROVAL, AUTO_ACCEPTED):
            for risk_status in (None, "accepted", "held"):
                with self.subTest(status=status, risk_status=risk_status):
                    run = _Run(status, risk_status=risk_status, calculation_error=self.ERROR)
                    self.assertFalse(can_approve_run("admin", run))
        released = _Run(PENDING_APPROVAL, risk_status="released", calculation_error=self.ERROR)
        self.assertTrue(can_approve_run("admin", released))

    def test_the_progress_line_does_not_tick_calculated(self):
        for status, state in ((DRAFT, "upcoming"), (HELD, "skipped"), (APPROVED, "skipped")):
            for error in (None, self.ERROR):
                with self.subTest(status=status, error=error):
                    run = _Run(status, risk_status="held", calculation_error=error)
                    steps = {s["key"]: s["state"] for s in run_progress(run)}
                    if error:
                        self.assertEqual(steps["calculated"], state)
                    else:
                        self.assertIn(steps["calculated"], ("done", "current"))

    def test_the_next_step_is_to_calculate_not_approve(self):
        for status in (DRAFT, PENDING_APPROVAL):
            with self.subTest(status=status):
                action = recommended_action_for(_Run(status, calculation_error=self.ERROR))
                self.assertEqual(action["key"], ACTION_CALCULATE)


class EmptyRunIsNotApprovableTests(unittest.TestCase):
    def test_zero_worker_run_is_not_approvable_by_any_role(self):
        empty = _Run(PENDING_APPROVAL, workers=0, net=0)
        for role in APPROVAL_ROLES:
            with self.subTest(role=role):
                self.assertFalse(can_approve_run(role, empty))

    def test_populated_run_is_still_approvable(self):
        populated = _Run(PENDING_APPROVAL, workers=12, net=5000)
        for role in APPROVAL_ROLES:
            with self.subTest(role=role):
                self.assertTrue(can_approve_run(role, populated))

    def test_none_worker_count_is_treated_as_empty(self):
        self.assertFalse(can_approve_run("admin", _Run(DRAFT, workers=None, net=0)))


if __name__ == "__main__":
    unittest.main()
