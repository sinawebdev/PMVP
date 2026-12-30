"""The seasonal look: which one applies today, if any.

A season is decoration only. It adds a class to ``<body>`` and one stylesheet
(static/season-christmas.css) to the site's own screens; it never touches a
payslip, an export, an email or an error page. To retire it, delete this module,
that stylesheet, macros/season.html and the ``season`` lines in the templates.

``SEASON_THEME`` overrides the calendar: ``auto`` (the default), ``off``, or
``christmas`` to preview it at any time of year.
"""

from datetime import datetime, timezone

CHRISTMAS = "christmas"
SETTINGS = ("auto", "off", CHRISTMAS)


def today():
    # Ghana keeps UTC all year, so the UTC date is the date in Accra.
    return datetime.now(timezone.utc).date()


def season_on(day):
    """``christmas`` from 1 December to 6 January inclusive, otherwise None."""
    if day.month == 12 or (day.month == 1 and day.day <= 6):
        return CHRISTMAS
    return None


def current_season(setting="auto", day=None):
    setting = (setting or "auto").strip().lower()
    if setting == "off":
        return None
    if setting == CHRISTMAS:
        return CHRISTMAS
    return season_on(day or today())


def greeting(season, day=None):
    """"Afehyia Pa" is the Akan greeting for the whole season; the English half
    turns to the New Year once Christmas and Boxing Day have passed."""
    if season != CHRISTMAS:
        return ""
    day = day or today()
    new_year = day.month == 1 or (day.month == 12 and day.day >= 27)
    return "Afehyia Pa! " + ("Happy New Year" if new_year else "Merry Christmas")
