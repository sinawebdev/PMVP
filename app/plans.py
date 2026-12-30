"""What each Payrolla plan includes: one table, read by every licence screen.

The plan names match the ones the Sinaforte licence tool signs into desktop
licences. A licence copies its plan's employee limit when it is created and may
be given another, so changing a limit here never alters a licence already agreed.

Nothing is switched off by plan yet. The features are shown on the licence
screens; enforcing them is a later step.
"""

from collections import namedtuple

# key -> what the customer reads.
FEATURES = {
    "payroll": "Payroll, approvals and payslip PDFs",
    "filing": "GRA PAYE file and bank listing",
    "history": "A record of every change",
    "delivery": "Payslips sent by SMS and email",
    "team": "Logins for your team",
    "import": "Staff import from Excel",
    "expenses": "Expense records with receipts",
    "raw_hours": "Payroll worked out from hours",
    "bureau": "Many client companies, with your own tax rate versions",
}

Plan = namedtuple("Plan", "key name employee_limit features")

_STARTER = ("payroll", "filing", "history")
_PROFESSIONAL = _STARTER + ("delivery", "team", "import", "expenses")
_ENTERPRISE = _PROFESSIONAL + ("raw_hours",)

PLANS = {
    plan.key: plan
    for plan in (
        Plan("starter", "Starter", 25, _STARTER),
        Plan("professional", "Professional", 100, _PROFESSIONAL),
        Plan("enterprise", "Enterprise", 500, _ENTERPRISE),
        Plan("bureau", "Bureau", 500, _ENTERPRISE + ("bureau",)),
    )
}


def plan_name(key):
    plan = PLANS.get(key)
    return plan.name if plan else (key or "").title()


def feature_labels(key):
    plan = PLANS.get(key)
    return [FEATURES[f] for f in plan.features] if plan else []
