"""The seasonal look: on by date, on the site's own screens, and nowhere else."""

import os
import re
import unittest
from datetime import date

os.environ["SKIP_DOTENV"] = "true"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["SEED_DEMO_DATA"] = "true"
os.environ["PERSISTENCE_REQUIRED"] = "false"

from app import create_app  # noqa: E402
from app.season import current_season, greeting  # noqa: E402

BODY = 'class="brand-shell-bg season-christmas"'
SHEET = "season-christmas.css"
STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "static")


class SeasonDatesTests(unittest.TestCase):
    def test_runs_from_the_first_of_december_to_the_sixth_of_january(self):
        for day, expected in (
            (date(2026, 11, 30), None),
            (date(2026, 12, 1), "christmas"),
            (date(2026, 12, 31), "christmas"),
            (date(2027, 1, 1), "christmas"),
            (date(2027, 1, 6), "christmas"),
            (date(2027, 1, 7), None),
            (date(2027, 6, 15), None),
        ):
            with self.subTest(day=day):
                self.assertEqual(current_season("auto", day), expected)

    def test_the_setting_overrides_the_calendar(self):
        self.assertIsNone(current_season("off", date(2026, 12, 25)))
        self.assertEqual(current_season("christmas", date(2026, 6, 1)), "christmas")

    def test_the_greeting_turns_to_the_new_year_after_boxing_day(self):
        self.assertEqual(greeting("christmas", date(2026, 12, 26)), "Afehyia Pa! Merry Christmas")
        self.assertEqual(greeting("christmas", date(2026, 12, 27)), "Afehyia Pa! Happy New Year")
        self.assertEqual(greeting("christmas", date(2027, 1, 6)), "Afehyia Pa! Happy New Year")
        self.assertEqual(greeting(None, date(2026, 12, 25)), "")


class SeasonPagesTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SEASON_THEME="christmas")

    def _get(self, path, email=None):
        client = self.app.test_client()
        if email:
            client.post("/login", data={"email": email, "password": "password123"})
        return client.get(path).get_data(as_text=True)

    def test_public_pages_and_both_portals_wear_it(self):
        for path, email in (("/", None), ("/login", None), ("/dashboard", "admin@payrolla.com"),
                            ("/company", "admin@contoso.com")):
            with self.subTest(path=path):
                html = self._get(path, email)
                self.assertIn(BODY, html)
                self.assertIn(SHEET, html)
                self.assertIn("Afehyia Pa!" if path != "/login" else "season-snow", html)
                # Snow is for the public pages; nothing moves behind the figures.
                self.assertEqual("season-snow" in html, email is None)

    def test_switched_off_leaves_no_trace(self):
        self.app.config["SEASON_THEME"] = "off"
        for path, email in (("/", None), ("/login", None), ("/dashboard", "admin@payrolla.com"),
                            ("/company", "admin@contoso.com")):
            with self.subTest(path=path):
                self.assertNotRegex(self._get(path, email), r"season-|Afehyia")

    def test_the_logo_wears_its_hat_without_being_redrawn(self):
        for path in ("/", "/login", "/privacy"):
            with self.subTest(path=path):
                html = self._get(path)
                self.assertRegex(html, r'<span class="season-hat"><img class="payrolla-lockup" src="[^"]*img/payrolla-logo\.svg"')
        # The portals draw the P on its own; the stylesheet hangs the hat on that.
        self.assertIn("brand-mark-anim", self._get("/dashboard", "admin@payrolla.com"))

    def test_error_pages_stay_plain(self):
        for email in (None, "admin@payrolla.com", "admin@contoso.com"):
            with self.subTest(email=email):
                html = self._get("/no-such-page", email)
                self.assertIn("brand-shell-bg", html)
                self.assertNotIn("season-", html)

    def test_payslips_and_messages_never_mention_it(self):
        root = os.path.join(self.app.root_path, "templates")
        for name in ("distribution/public_payslip.html", "distribution/link_expired.html"):
            with open(os.path.join(root, name), encoding="utf-8") as handle:
                source = handle.read()
            with self.subTest(template=name):
                self.assertNotIn("season", source)
                self.assertNotIn("extends", source)  # so it cannot inherit the look either
        for name in ("pdf_service.py", "excel_utils.py", "invites.py", "distribution/render.py"):
            with open(os.path.join(self.app.root_path, name), encoding="utf-8") as handle:
                with self.subTest(module=name):
                    self.assertNotIn("season", handle.read())


class SeasonStylesheetTests(unittest.TestCase):
    """Decoration must not be able to change a control or block a click."""

    def setUp(self):
        with open(os.path.join(STATIC, SHEET), encoding="utf-8") as handle:
            self.css = re.sub(r"/\*.*?\*/", "", handle.read(), flags=re.S)

    def test_every_rule_is_scoped_to_the_season(self):
        selectors = [s.strip() for block in re.findall(r"([^{}]+)\{", self.css)
                     for s in block.split(",")]
        for selector in selectors:
            if not selector or selector.startswith("@") or selector in ("from", "to", "50%"):
                continue
            if selector.startswith("("):  # the tail of a comma-separated media query
                continue
            with self.subTest(selector=selector):
                self.assertTrue(selector.startswith(".season-christmas"))

    def test_it_names_no_control_or_status_and_yields_to_reduced_motion(self):
        self.assertNotRegex(self.css, r"\.btn|\.lp-btn|\.badge|\.alert|payrolla-lockup|table|input")
        # The hat hangs on the logo; no rule may restyle the logo itself.
        self.assertNotRegex(self.css, r"\.brand-mark-anim(?!::after)")
        self.assertIn("prefers-reduced-motion: reduce", self.css)
        self.assertRegex(self.css, r"@media print")
        self.assertEqual(self.css.count("pointer-events: none"), 3)  # the lights, the hat, the snow

    def test_artwork_exists(self):
        for name in re.findall(r'url\("([^"]+)"\)', self.css):
            self.assertTrue(os.path.isfile(os.path.join(STATIC, name)), name)


if __name__ == "__main__":
    unittest.main()
