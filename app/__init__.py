import os
import re
import secrets
import threading
import time
from datetime import timedelta
from urllib.parse import urlsplit

import click

from dotenv import load_dotenv
from flask import Flask, flash, redirect, render_template, request, session, url_for
from flask_login import LoginManager, user_logged_in
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect

db = SQLAlchemy()
login_manager = LoginManager()
login_manager.login_view = "auth.login"
csrf = CSRFProtect()

from flask_migrate import Migrate

migrate = Migrate()


def https_url_or_none(value):
    """Accept an absolute HTTPS download URL; ignore invalid configuration."""
    value = (value or "").strip()
    try:
        parts = urlsplit(value)
        if parts.scheme == "https" and parts.hostname and not any(c.isspace() for c in value):
            return value
    except ValueError:
        pass
    return None


def resolve_database_uri(local_sqlite_path):
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        if database_url.startswith("postgres://"):
            database_url = database_url.replace("postgres://", "postgresql://", 1)
        return database_url
    return f"sqlite:///{local_sqlite_path}"


def database_type_label(database_uri):
    # Match both the bare "postgresql://" form and the driver-qualified
    # "postgresql+psycopg2://" form (the DATABASE_URL shape the Supabase pooler
    # uses). Without the "+driver" case this returns "Other", which silently
    # skips the Supabase connection-resilience engine options below.
    if str(database_uri or "").startswith(("postgresql://", "postgresql+")):
        return "PostgreSQL"
    if str(database_uri or "").startswith("sqlite"):
        return "SQLite"
    return "Other"


def assert_persistent_database_config(app):
    database_uri = app.config["SQLALCHEMY_DATABASE_URI"]
    is_production = app.config.get("IS_PRODUCTION", False)
    persistence_required = (
        os.getenv("PERSISTENCE_REQUIRED", "true" if is_production else "false").lower()
        == "true"
    )
    if persistence_required and not os.getenv("DATABASE_URL"):
        raise RuntimeError(
            "DATABASE_URL is required for deployed Payrolla persistence. "
            "Do not run production on local SQLite."
        )
    if persistence_required and str(database_uri).startswith("sqlite"):
        raise RuntimeError(
            "Persistent PostgreSQL storage is required for deployment; SQLite files "
            "will not survive Render/Railway restarts."
        )


def format_ghana_cedis(value):
    try:
        amount = float(value or 0)
    except (TypeError, ValueError):
        amount = 0
    return f"GH₵ {amount:,.2f}"


def format_duration(seconds):
    """Human duration for the monitoring dashboard: 45 -> '45s', 125 -> '2m 5s',
    3700 -> '1h 1m'. None/negative -> '—'."""
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "—"
    if total < 0:
        return "—"
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h {mins}m" if mins else f"{hours}h"


def format_relative(moment):
    """'5 minutes ago' / 'Yesterday' / '12 Mar 2026' for any stored timestamp.

    The activity timeline has read this way since the dashboard redesign, via
    app.events.relative_time; exposing it as a filter is what lets the rest of
    the product stop printing bare ``2026-08-04 19:13`` — a format that states
    no timezone, reads as identical whether it happened four minutes or four
    months ago, and makes a nonsense value (a timestamp in the future, a clock
    skewed between two app servers) completely invisible. The exact moment is
    never lost: every caller pairs this with a <time datetime> and a title.
    """
    from app.events import relative_time

    return relative_time(moment)


def format_file_size(num_bytes):
    """Human file size for stored attachments: 900 -> '900 B', 20480 -> '20 KB',
    5242880 -> '5.0 MB'. None/negative -> '—'.

    MB keeps one decimal because the receipt limit is stated in whole MB — a
    user comparing a rejected file against "10 MB" needs to see 10.4, not 10.
    """
    try:
        size = int(num_bytes)
    except (TypeError, ValueError):
        return "—"
    if size < 0:
        return "—"
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def resolve_display_name(user):
    """The human name to greet ``user`` by. Empty string for anonymous users.

    Fallback order, first non-empty wins:

      1. ``display_name`` — an explicit preferred name, if the schema grows one
      2. ``full_name``    — likewise
      3. ``name``         — today's User column, which holds the full name
      4. the email's local part, humanised ("john.mensah" -> "John Mensah")

    The full email address is deliberately never returned: an address is an
    identifier, not a name, and greeting someone by it reads as a bug. Step 4
    only ever exposes the part before the ``@``.

    Steps 1-2 are checked via getattr so adding either column later personalises
    every greeting with no template change.
    """
    if user is None or not getattr(user, "is_authenticated", True):
        return ""
    for attribute in ("display_name", "full_name", "name"):
        value = str(getattr(user, attribute, "") or "").strip()
        if value:
            return value
    local_part = str(getattr(user, "email", "") or "").split("@", 1)[0].strip()
    if not local_part:
        return ""
    humanised = re.sub(r"[._+-]+", " ", local_part).strip()
    return humanised.title() if humanised else local_part


# Courtesy titles a name may start with. The account button shows one short
# word, and "Mr" alone identifies nobody.
_TITLES = {"mr", "mrs", "ms", "miss", "mx", "dr", "prof", "rev", "sir", "madam", "hon"}


def account_label(name):
    """``(short name, initials)`` for the account button.

    Leading courtesy titles are skipped while a name remains: "Mr Nartey" ->
    ("Nartey", "N"), "Ama Boateng" -> ("Ama", "AB"). A bare title is kept, so
    the button never goes blank."""
    parts = (name or "").split()
    while len(parts) > 1 and parts[0].rstrip(".").lower() in _TITLES:
        parts = parts[1:]
    if not parts:
        return "", ""
    return parts[0], "".join(part[:1] for part in parts[:2]).upper()


def format_role_label(value):
    """Human-readable name for a role string.

    Canonicalised through :func:`app.roles.normalise_role` first, so a historical
    row still carrying a pre-rename alias (an audit entry written before the
    ``chrisnat_*`` -> ``payrolla_*`` migration) renders under the current name
    instead of showing retired branding beside the new one.
    """
    from app.roles import normalise_role

    labels = {
        "admin": "Admin",
        "md": "MD",
        "payrolla_admin": "Payrolla Admin",
        "payrolla_reviewer": "Payrolla Reviewer",
        "accounts_officer": "Accounts Officer",
        "payroll_officer": "Payroll Officer",
        "operations_supervisor": "Operations Supervisor",
        "client_admin": "Client Admin",
        "client_preparer": "Client Preparer",
        "client_user": "Client User",
        "viewer": "Viewer",
    }
    canonical = normalise_role(value)
    return labels.get(canonical, canonical.replace("_", " ").title())


# Environments that must be told to us explicitly. Anything not on one of these
# lists is treated as production — see detect_is_production.
_DEVELOPMENT_ENVIRONMENTS = {"development", "dev", "local", "test", "testing"}
_PRODUCTION_ENVIRONMENTS = {"production", "prod", "staging", "live"}
# A packaged single-firm desktop install (Payrolla Desktop): a bundled Flask
# process serving 127.0.0.1 over plain HTTP against a local SQLite file. It is
# neither of the above and fits badly under both, which is why it is named
# rather than approximated:
#
#   * as *production* it cannot boot at all — persistence would demand
#     DATABASE_URL/PostgreSQL, and SESSION_COOKIE_SECURE would stop the browser
#     returning the session cookie over http://127.0.0.1, so login would fail.
#   * as *development* it would silently accept the things development is
#     allowed to be sloppy about: per-process signing keys and a boot-time seed.
#     On a desktop app — which restarts constantly, unlike a Render dyno — an
#     ephemeral key logs the operator out and breaks every payslip link already
#     sent on every launch.
#
# So desktop takes the deployment-shaped half of each: not production (SQLite
# and a plain-HTTP cookie are correct here), but held to production's key and
# seeding contracts. See the guards in create_app.
_DESKTOP_ENVIRONMENTS = {"desktop"}


def declared_environment():
    """The environment this process claims to be, lowercased. "" when silent."""
    return (os.getenv("APP_ENV") or os.getenv("FLASK_ENV") or "").strip().lower()


def detect_is_desktop():
    """Whether this process is a packaged desktop install (``APP_ENV=desktop``).

    Never inferred. A desktop install is built deliberately by
    ``scripts/build_desktop.py`` and launched by a launcher that sets this, so
    there is no "looks like desktop" heuristic to get wrong — and nothing that
    forgot to declare itself should be handed desktop's relaxed transport rules.
    """
    return declared_environment() in _DESKTOP_ENVIRONMENTS


def detect_is_production():
    """Whether this process is a real deployment. **Fails closed.**

    The old rule was ``RENDER == "true"`` or ``RAILWAY_ENVIRONMENT`` set or
    ``FLASK_ENV == "production"``, and ``render.yaml`` asserted none of them — it
    relied entirely on Render happening to inject ``RENDER=true``. Anything that
    detail missed (a container built from the Dockerfile, a new host, a shell
    running ``flask`` for a migration, a platform that renames its variables)
    silently ran as *development*: session cookies without ``Secure``, no HSTS,
    demo login hints eligible, and — before the SECRET_KEY guard — a published
    signing key. Every one of those failures is silent, and each defaults to the
    less safe answer.

    So the question is inverted. Development is the claim that has to be made,
    by setting ``APP_ENV``/``FLASK_ENV`` to a development value. An environment
    that says nothing is assumed to be production, where a mistake costs an
    unnecessary boot failure (loud, and fixed by one env var) rather than a
    quietly insecure deployment. Same principle as the SECRET_KEY guard.
    """
    declared = declared_environment()
    if declared in _DEVELOPMENT_ENVIRONMENTS or declared in _DESKTOP_ENVIRONMENTS:
        return False
    # Everything else is production: an explicit production value, a platform
    # hint (RENDER / RAILWAY_ENVIRONMENT), an unrecognised value, and — the case
    # that matters — nothing at all. Those all share one answer now, so there is
    # no branch left to write; the lists above stay as the documented vocabulary.
    return True


def create_app():
    if os.getenv("SKIP_DOTENV", "false").lower() != "true":
        load_dotenv()

    # instance_path normally derives from where this package sits on disk, which
    # is correct for a checkout and wrong for anything packaged: under PyInstaller
    # the package lives in the extracted bundle (a temp dir wiped on exit) or in a
    # read-only Program Files directory. Three writable locations hang off it —
    # the SQLite database, IMPORT_SESSION_FOLDER and STORAGE_ROOT — so all three
    # would silently vanish between launches or fail to open at all.
    #
    # PAYROLLA_INSTANCE_PATH relocates the lot to somewhere the installing user
    # can actually write (%LOCALAPPDATA%\Payrolla\<install_id>). Unset, Flask's
    # own default applies and nothing changes for the web app. It must be an
    # absolute path; Flask rejects a relative one, which is the right answer —
    # resolving it against a packaged process's unpredictable CWD would scatter
    # databases wherever the shortcut happened to start from.
    app = Flask(
        __name__,
        instance_relative_config=True,
        instance_path=os.getenv("PAYROLLA_INSTANCE_PATH") or None,
    )
    is_production = detect_is_production()
    is_desktop = detect_is_desktop()
    app.config["IS_PRODUCTION"] = is_production
    app.config["IS_DESKTOP"] = is_desktop
    # There is deliberately NO hardcoded fallback secret. A committed fallback is
    # a published signing key: any deployment that failed to identify itself as
    # production (the Dockerfile used to do exactly that) would sign session
    # cookies and payslip links with a value anyone can read out of git, and
    # forging a cookie for any user — including payrolla_admin — becomes trivial.
    #
    # Absent SECRET_KEY, dev/test get a fresh random key per process. That keeps
    # local work and the suite running, while making a misidentified deployment
    # fail LOUDLY (sessions stop surviving a restart, and every gunicorn worker
    # disagrees) instead of silently signing with a known key.
    _secret_from_env = os.getenv("SECRET_KEY")
    app.config["SECRET_KEY"] = _secret_from_env or secrets.token_hex(32)
    # --- Product identity (single config seam) ---
    # De-hardcodes the product/company names so a rebrand or white-label is a
    # config change, not a cross-template sweep. Every user-facing surface reads
    # these (title, sidebar, login, emails, payslip PDF) via inject_app_identity.
    #   APP_NAME       — full product name (browser title, marketing)
    #   APP_BRAND_NAME — wordmark shown in-app (sidebar, email header)
    #   APP_SHORT_NAME — subtitle under the wordmark
    #   APP_BRAND_MARK — the single-glyph logo tile (the Payrolla "P")
    #   APP_TAGLINE    — one-line product descriptor for login/landing/footer
    #   COMPANY_NAME   — the company behind the product; legal/footer attribution
    #                    only, never in nav/app chrome (Sinaforte stays quiet)
    app.config["APP_NAME"] = os.getenv("APP_NAME", "Payrolla")
    app.config["APP_BRAND_NAME"] = os.getenv("APP_BRAND_NAME", "Payrolla")
    app.config["APP_SHORT_NAME"] = os.getenv("APP_SHORT_NAME", "Payroll & HR")
    app.config["APP_BRAND_MARK"] = os.getenv("APP_BRAND_MARK", "P")
    app.config["APP_TAGLINE"] = os.getenv(
        "APP_TAGLINE", "Modern payroll, compliance & workforce management"
    )
    app.config["COMPANY_NAME"] = os.getenv("COMPANY_NAME", "Sinaforte Technologies")
    # A bureau to name as employer on operator-side exports, in place of the
    # run's own company. Blank by default on the web and desktop alike: each
    # company is the employer on its own GRA forms. The live site printed
    # "Chrisnat Limited" here until 2026-11-10, and the owner asked for the
    # company instead. Set it only for a deployment that files as a bureau.
    app.config["OPERATOR_EMPLOYER_NAME"] = os.getenv("OPERATOR_EMPLOYER_NAME", "").strip()
    # The address the privacy policy and terms give for questions and data
    # requests, so it must be a mailbox someone reads.
    app.config["SUPPORT_EMAIL"] = os.getenv("SUPPORT_EMAIL", "support@payrollagh.com")
    # Act 843 s.27(2)(b) wants the responsible party's address in the privacy
    # notice. Blank until the business has given one; the pages then omit it.
    app.config["COMPANY_ADDRESS"] = (os.getenv("COMPANY_ADDRESS") or "").strip()
    app.config["SERVICE_SLUG"] = os.getenv("SERVICE_SLUG", "payrolla")
    # The seasonal look: auto (by date), off, or christmas to preview it.
    from app.season import SETTINGS as season_settings

    app.config["SEASON_THEME"] = (os.getenv("SEASON_THEME") or "auto").strip().lower()
    if app.config["SEASON_THEME"] not in season_settings:
        app.logger.warning("SEASON_THEME ignored: use auto, off or christmas")
        app.config["SEASON_THEME"] = "auto"
    # Public desktop installer hosted outside this app. Per-firm builds carry
    # their customer's license and must not be used for a general download.
    # Which request header carries the real client address (app.client_ip).
    # Cloudflare sets CF-Connecting-IP on every request to a Render service;
    # set this empty to use the socket address instead.
    app.config["CLIENT_IP_HEADER"] = os.getenv("CLIENT_IP_HEADER", "CF-Connecting-IP")
    app.config["ON_RENDER"] = bool(os.getenv("RENDER"))
    _download = os.getenv("DESKTOP_DOWNLOAD_URL", "")
    app.config["DESKTOP_DOWNLOAD_URL"] = https_url_or_none(_download)
    if _download.strip() and not app.config["DESKTOP_DOWNLOAD_URL"]:
        app.logger.warning("DESKTOP_DOWNLOAD_URL ignored: it must be an absolute https:// URL")
    # What /desktop/latest.json tells installed desktop copies (app.desktop_release).
    from app.desktop_release import release_config

    app.config.update(release_config(os.environ))
    if os.getenv("DESKTOP_LATEST_VERSION", "").strip() and not app.config["DESKTOP_LATEST_VERSION"]:
        app.logger.warning("DESKTOP_LATEST_VERSION ignored: use major.minor.patch, e.g. 0.2.0")
    # Desktop trial licences (app.desktop_licences). The key is the dedicated
    # server trial key, never the master key; without it the feature is off.
    app.config["TRIAL_LICENCE_SIGNING_KEY"] = (os.getenv("TRIAL_LICENCE_SIGNING_KEY") or "").strip()
    app.config["TRIAL_LICENCE_EXPIRY"] = os.getenv("TRIAL_LICENCE_EXPIRY", "2027-03-31")
    app.config["TRIAL_MAX_EMPLOYEES"] = int(os.getenv("TRIAL_MAX_EMPLOYEES", "500"))
    # The offer as advertised. Both dates moved to 31 March 2027 on 2026-12-30
    # (from 31 December and 31 January), so firms on the trial keep working
    # while paid licences are being built.
    app.config["TRIAL_OFFER_ENDS"] = os.getenv("TRIAL_OFFER_ENDS", "2027-03-31")
    # Sign-in hints on the login page. Only meaningful where the demo roster was
    # actually seeded, and hard-off in production — a real deployment must never
    # advertise accounts, seeded or not.
    # Desktop counts as "a real deployment" here even though it is not
    # production: it sits in front of a paying firm's staff, so it must never
    # advertise an account on its login page.
    app.config["SHOW_DEMO_LOGINS"] = (
        not is_production
        and not is_desktop
        and os.getenv("SEED_DEMO_DATA", "false").lower() == "true"
        and os.getenv("SHOW_DEMO_LOGINS", "true").lower() == "true"
    )
    app.config["SQLALCHEMY_DATABASE_URI"] = resolve_database_uri(
        os.path.join(app.instance_path, "payrolla.db")
    )
    assert_persistent_database_config(app)
    # Production must sign with a key the operator set and can rotate. An
    # ephemeral per-process key would log every user out on each restart and
    # differ between gunicorn workers, so refuse to boot rather than limp.
    # Ordered after the persistence check so the DATABASE_URL failure still
    # surfaces first.
    #
    # Desktop is held to the same contract, and for a sharper reason: a desktop
    # app is restarted constantly — every time the operator closes the window —
    # where a Render dyno restarts on deploy. A per-process key there means being
    # logged out on every launch. The launcher generates one on first run and
    # persists it beside the database precisely so this stays stable.
    if (is_production or is_desktop) and not _secret_from_env:
        raise RuntimeError(
            "SECRET_KEY must be set to a strong random value in "
            f"{'desktop' if is_desktop else 'production'} — refusing to start "
            "without one."
        )

    # --- Message-body logging (development only) ---
    # A rendered payslip message is the worker's net pay, deductions and name,
    # and the recipient is their personal phone/email. Logging either ships PII
    # and salary data to wherever logs are aggregated, retained far longer than
    # the payslip, and readable by a much wider audience than the one worker.
    #
    # So the bodies are off by default and can only be turned on deliberately,
    # by name. Production does not merely ignore the flag — it refuses to boot
    # with it enabled, because a deployment that *thinks* it wants payslip text
    # in its logs is misconfigured, and silently ignoring the request would hide
    # that. Same fail-loud principle as the SECRET_KEY guard above.
    _log_bodies = os.getenv("LOG_MESSAGE_BODIES", "false").lower() in {"1", "true", "yes", "on"}
    if is_production and _log_bodies:
        raise RuntimeError(
            "LOG_MESSAGE_BODIES must not be enabled in production — it writes "
            "payslip contents (salary, deductions, names) into the application "
            "log. Unset it, or run with it only on a development machine."
        )
    app.config["LOG_MESSAGE_BODIES"] = _log_bodies and not is_production
    database_type = database_type_label(app.config["SQLALCHEMY_DATABASE_URI"])
    app.config["DATABASE_TYPE_LABEL"] = database_type

    # Connection resilience for the Supabase-hosted Postgres. Without these,
    # SQLAlchemy's default pool eventually hands out a connection the pooler has
    # already dropped after an idle period, and the first query on that dead
    # socket fails with 'SSL error: decryption failed or bad record mac' (the
    # Flask-Login user-loader SELECT was the visible casualty). pool_pre_ping
    # tests and transparently replaces a stale connection before use;
    # pool_recycle retires one before Supabase's idle timeout; TCP keepalives
    # keep an otherwise-idle connection from being reaped. Postgres only — these
    # connect_args are invalid for the local SQLite fallback.
    if database_type == "PostgreSQL":
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
            "pool_pre_ping": True,
            "pool_recycle": 280,
            "connect_args": {
                "connect_timeout": 10,
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 5,
            },
        }
    startup_message = (
        "Using PostgreSQL database"
        if database_type == "PostgreSQL"
        else "Using local SQLite database"
    )
    print(startup_message)
    app.logger.info(startup_message)
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = (
        os.getenv("SESSION_COOKIE_SECURE", "true" if is_production else "false").lower()
        == "true"
    )
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)
    # Login rate limiting (app/login_throttle.py). Counted per IP and per account
    # independently; whichever trips first locks the login route for that key.
    # Five attempts in fifteen minutes leaves room for ordinary mistyping while
    # making an online guessing run useless.
    app.config["LOGIN_MAX_ATTEMPTS"] = int(os.getenv("LOGIN_MAX_ATTEMPTS", 5))
    app.config["LOGIN_ATTEMPT_WINDOW_SECONDS"] = int(
        os.getenv("LOGIN_ATTEMPT_WINDOW_SECONDS", 900)
    )
    app.config["LOGIN_LOCKOUT_SECONDS"] = int(os.getenv("LOGIN_LOCKOUT_SECONDS", 900))
    app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_CONTENT_LENGTH", 16 * 1024 * 1024))
    # Standard uploads stream through tempfile and raw uploads stage in
    # IMPORT_SESSION_FOLDER; there is no reader for a persistent UPLOAD_FOLDER, so
    # it is not configured (removed dead config in Phase 5).
    # The one writable path that was derived from the package location rather
    # than the instance path, and the only one with no override — so relocating
    # instance_path (above) moved the database and left generated exports trying
    # to write inside the bundle. Same os.getenv shape as STORAGE_ROOT below;
    # unset, it resolves exactly where it always has.
    app.config["EXPORT_FOLDER"] = os.path.abspath(
        os.getenv("EXPORT_FOLDER", os.path.join(app.root_path, "..", "exports"))
    )
    app.config["IMPORT_SESSION_FOLDER"] = os.path.join(
        app.instance_path, "import_sessions"
    )

    # --- Persistent object storage (app/storage.py) ---
    # Files the app must keep, addressed by an opaque storage key rather than a
    # path so the backend can change without touching callers. "local" writes
    # under STORAGE_ROOT; Supabase Storage is the planned alternative and needs
    # only a new backend class plus STORAGE_BACKEND=supabase.
    app.config["STORAGE_BACKEND"] = os.getenv("STORAGE_BACKEND", "local")
    # Under instance/ deliberately: outside the package, so stored files are
    # never importable, never served statically, and can only leave through a
    # route that has checked tenant ownership.
    app.config["STORAGE_ROOT"] = os.path.abspath(
        os.getenv("STORAGE_ROOT", os.path.join(app.instance_path, "storage"))
    )
    # Per-receipt ceiling, enforced in app/receipts.py. Well under the global
    # MAX_CONTENT_LENGTH above so an oversized receipt gets a field-level
    # validation message rather than Werkzeug's bare 413.
    app.config["RECEIPT_MAX_BYTES"] = int(
        os.getenv("RECEIPT_MAX_BYTES", 10 * 1024 * 1024)
    )
    # Per-spreadsheet ceiling, enforced in app/spreadsheet_uploads.py. Also well
    # under MAX_CONTENT_LENGTH, for the same reason as receipts: a field-level
    # message beats Werkzeug's bare 413, which fires before any view runs.
    app.config["SPREADSHEET_MAX_BYTES"] = int(
        os.getenv("SPREADSHEET_MAX_BYTES", 8 * 1024 * 1024)
    )
    # Zip-bomb thresholds for .xlsx (a zip archive). Defaults leave a wide margin
    # over real workbooks — this repo's own exports run 2-5x on 9-17 entries —
    # while staying far below DEFLATE's ~1032:1 theoretical maximum.
    app.config["WORKBOOK_MAX_ENTRIES"] = int(os.getenv("WORKBOOK_MAX_ENTRIES", 1024))
    app.config["WORKBOOK_MAX_UNCOMPRESSED_BYTES"] = int(
        os.getenv("WORKBOOK_MAX_UNCOMPRESSED_BYTES", 256 * 1024 * 1024)
    )
    app.config["WORKBOOK_MAX_COMPRESSION_RATIO"] = float(
        os.getenv("WORKBOOK_MAX_COMPRESSION_RATIO", 200.0)
    )

    # Raw-hours engine bank whitelist (config, never hardcoded in a formula —
    # the DZ workbook's nested-IF listed 10 banks inline). A net-pay worker whose
    # bank is on this list is routed to the bank schedule; everyone else goes to
    # cash/PV. Override with a comma-separated RAW_BANK_WHITELIST env var.
    _default_banks = (
        "ADB,SG-GH,GCB,GCB BANK,FBN,FIRST BANK,ECOBANK,ACCESS,ACCESS BANK,"
        "NIB,CBG,CONSOLIDATED BANK,ZENITH,GT BANK,GTBANK,STANBIC,ABSA,"
        "FIDELITY,CAL BANK,CALBANK,REPUBLIC,PRUDENTIAL,UBA,BANK OF AFRICA,"
        "SOCIETE GENERALE,STANDARD CHARTERED,ADB BANK,NATIONAL INVESTMENT BANK"
    )
    app.config["RAW_BANK_WHITELIST"] = [
        b.strip() for b in os.getenv("RAW_BANK_WHITELIST", _default_banks).split(",")
        if b.strip()
    ]

    # --- Payslip distribution channels ---
    # Each channel defaults to a console backend (logs only, no credentials, no network).
    # Set the matching *_BACKEND + credentials to go live per channel.
    app.config["SMS_BACKEND"] = os.getenv("SMS_BACKEND", "console")  # console|hubtel|sasusync
    app.config["SMS_SENDER_ID"] = os.getenv("SMS_SENDER_ID")
    app.config["SMS_HUBTEL_CLIENT_ID"] = os.getenv("SMS_HUBTEL_CLIENT_ID")
    app.config["SMS_HUBTEL_CLIENT_SECRET"] = os.getenv("SMS_HUBTEL_CLIENT_SECRET")
    app.config["SMS_HUBTEL_BASE_URL"] = os.getenv(
        "SMS_HUBTEL_BASE_URL", "https://sms.hubtel.com/v1/messages/send"
    )
    app.config["WHATSAPP_BACKEND"] = os.getenv("WHATSAPP_BACKEND", "console")  # console|cloud
    app.config["WHATSAPP_TOKEN"] = os.getenv("WHATSAPP_TOKEN")
    app.config["WHATSAPP_PHONE_NUMBER_ID"] = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
    app.config["WHATSAPP_API_VERSION"] = os.getenv("WHATSAPP_API_VERSION", "v21.0")
    app.config["WHATSAPP_BASE_URL"] = os.getenv("WHATSAPP_BASE_URL", "https://graph.facebook.com")
    # Delivery-receipt webhooks (Phase 4, Slice 4). Endpoints stay disabled (404)
    # until their secret/token is set, so an unconfigured deployment can't be
    # spoofed. Meta: verify token for the subscription handshake + optional app
    # secret for X-Hub-Signature-256. Hubtel: a shared secret on the callback URL.
    app.config["WHATSAPP_VERIFY_TOKEN"] = os.getenv("WHATSAPP_VERIFY_TOKEN")
    app.config["WHATSAPP_APP_SECRET"] = os.getenv("WHATSAPP_APP_SECRET")
    app.config["HUBTEL_WEBHOOK_SECRET"] = os.getenv("HUBTEL_WEBHOOK_SECRET")
    app.config["EMAIL_BACKEND"] = os.getenv("EMAIL_BACKEND", "console")  # console|smtp|apps_script
    # apps_script: a Google Apps Script web app under the sender's Gmail
    # (scripts/gmail_relay/Code.gs). Render's free plan blocks outbound SMTP,
    # so mail leaves over HTTPS instead; Google allows 100 recipients a day.
    app.config["APPS_SCRIPT_MAIL_URL"] = https_url_or_none(os.getenv("APPS_SCRIPT_MAIL_URL", ""))
    app.config["APPS_SCRIPT_MAIL_SECRET"] = os.getenv("APPS_SCRIPT_MAIL_SECRET")
    app.config["DEFAULT_FROM_EMAIL"] = os.getenv("DEFAULT_FROM_EMAIL", "payroll@payrolla.app")
    # Optional sender display name and reply-to (Phase 3, Slice 9). Both optional
    # so existing config keeps working: with neither set, From is the bare
    # DEFAULT_FROM_EMAIL and no Reply-To header is added.
    app.config["EMAIL_SENDER_NAME"] = os.getenv("EMAIL_SENDER_NAME", app.config["APP_NAME"])
    app.config["EMAIL_REPLY_TO"] = os.getenv("EMAIL_REPLY_TO")
    # Accent colour for the branded email header/button — Payrolla Deep Teal.
    app.config["EMAIL_BRAND_COLOR"] = os.getenv("EMAIL_BRAND_COLOR", "#0D4D4D")
    # Optionally attach the payslip PDF to the email (off by default — v1 sends a
    # tokenized link). When on, the attachment is validated (exists, non-empty,
    # under the size cap) and silently skipped if it fails, so a bad attachment
    # never blocks the email.
    app.config["EMAIL_ATTACH_PAYSLIP_PDF"] = (
        os.getenv("EMAIL_ATTACH_PAYSLIP_PDF", "false").lower() == "true"
    )
    app.config["EMAIL_MAX_ATTACHMENT_BYTES"] = int(
        os.getenv("EMAIL_MAX_ATTACHMENT_BYTES", str(5 * 1024 * 1024))
    )
    app.config["SMTP_HOST"] = os.getenv("SMTP_HOST")
    app.config["SMTP_PORT"] = int(os.getenv("SMTP_PORT", "587"))
    app.config["SMTP_USERNAME"] = os.getenv("SMTP_USERNAME")
    app.config["SMTP_PASSWORD"] = os.getenv("SMTP_PASSWORD")
    app.config["SMTP_USE_TLS"] = os.getenv("SMTP_USE_TLS", "true").lower() == "true"

    # No-login payslip links: PUBLIC_BASE_URL is the public host used in the link we send
    # (falls back to the request host when unset); PAYSLIP_LINK_MAX_AGE is the link lifetime.
    app.config["PUBLIC_BASE_URL"] = os.getenv("PUBLIC_BASE_URL")
    # SITE_URL is the one address search engines and link previews should credit
    # (canonical link, Open Graph, sitemap, robots.txt). It is fixed rather than
    # read from the request: behind Render the request arrives as http://, and
    # the same app also answers on its onrender.com host.
    app.config["SITE_URL"] = (os.getenv("SITE_URL") or "https://payrollagh.com").rstrip("/")
    # 5 days, down from 30. A payslip link is opened within hours of delivery in
    # practice, so a month-long window was exposure bought for almost nothing —
    # and a worker who misses it can be sent a fresh link. Tunable without a
    # code change; revocation (below) is the answer to a link sent in error.
    app.config["PAYSLIP_LINK_MAX_AGE"] = int(
        os.getenv("PAYSLIP_LINK_MAX_AGE", str(60 * 60 * 24 * 5))
    )
    # Payslip links are signed with their OWN key, never the session key. The
    # whole point of the separation is that a leaked SECRET_KEY must not also
    # mint payslip links for arbitrary item ids — so this is a genuinely
    # independent secret, not one derived from SECRET_KEY (a derivation shares
    # the compromise it is meant to contain).
    #
    # Same fail-closed contract as SECRET_KEY: production and desktop must be
    # given one and refuse to boot otherwise, while dev/test get a per-process
    # random value so local work and the suite still run.
    #
    # Desktop is included for a reason beyond consistency: this key is what makes
    # an already-delivered payslip link keep working. A per-process value would
    # silently invalidate every link the firm has sent the moment the operator
    # closes and reopens the app — the failure lands on the worker opening the
    # link, not on the person who restarted it.
    _payslip_key_from_env = os.getenv("PAYSLIP_TOKEN_KEY")
    if (is_production or is_desktop) and not _payslip_key_from_env:
        raise RuntimeError(
            "PAYSLIP_TOKEN_KEY must be set to a strong random value in "
            f"{'desktop' if is_desktop else 'production'} — payslip links are "
            "signed with a key separate from SECRET_KEY, so that a compromised "
            "session key cannot forge payslip links."
        )
    # Setting it to a copy of SECRET_KEY satisfies the check above while
    # delivering none of the separation, so that is refused too.
    if (is_production or is_desktop) and _payslip_key_from_env == _secret_from_env:
        raise RuntimeError(
            "PAYSLIP_TOKEN_KEY must differ from SECRET_KEY — an identical value "
            "provides no separation between session cookies and payslip links."
        )
    app.config["PAYSLIP_TOKEN_KEY"] = _payslip_key_from_env or secrets.token_hex(32)

    # SasuSync settings and the SMS boot guards (PUBLIC_BASE_URL, credentials,
    # no SMS on desktop) — see app/sms_config.py.
    from app.sms_config import load_sms_config

    load_sms_config(app, is_production=is_production, is_desktop=is_desktop)

    # --- Distribution queue worker (Phase 3, Slice 1) ---
    # No separate worker dyno/service exists yet (Render's plan is a single web
    # process), so the default is an in-process polling thread inside the web
    # process itself — durable because the queue lives in Postgres, not memory.
    # A real `flask distribution-worker` process (see the CLI command below) can
    # take over later just by setting DISTRIBUTION_WORKER_INLINE=false once a
    # dedicated worker dyno exists; claiming a batch is row-locked either way, so
    # both can safely run at once during a migration between the two.
    app.config["DISTRIBUTION_WORKER_POLL_INTERVAL"] = int(
        os.getenv("DISTRIBUTION_WORKER_POLL_INTERVAL", "3")
    )
    app.config["DISTRIBUTION_WORKER_INLINE"] = (
        os.getenv("DISTRIBUTION_WORKER_INLINE", "true" if is_production else "false").lower()
        == "true"
    )
    # Retry policy (Phase 3, Slice 3). MAX_ATTEMPTS caps *automatic* retries of a
    # failed delivery (the first send counts as attempt 1); once reached the
    # delivery is a final failure. Automatic retries back off exponentially:
    # BACKOFF_SECONDS * 2**(attempts-1). A manual "resend failed" is the operator
    # override and is not bounded by MAX_ATTEMPTS.
    app.config["DISTRIBUTION_MAX_ATTEMPTS"] = int(
        os.getenv("DISTRIBUTION_MAX_ATTEMPTS", "3")
    )
    app.config["DISTRIBUTION_RETRY_BACKOFF_SECONDS"] = int(
        os.getenv("DISTRIBUTION_RETRY_BACKOFF_SECONDS", "60")
    )
    # Stuck-batch recovery (Phase 5). A batch left in `running` because its worker
    # died mid-send is requeued once its started_at is older than STALE_SECONDS
    # (set comfortably above the longest plausible batch runtime so a live, busy
    # worker is never falsely reclaimed). A batch reclaimed more than MAX_RECLAIMS
    # times is failed instead of looping forever.
    app.config["DISTRIBUTION_BATCH_STALE_SECONDS"] = int(
        os.getenv("DISTRIBUTION_BATCH_STALE_SECONDS", "900")
    )
    app.config["DISTRIBUTION_BATCH_MAX_RECLAIMS"] = int(
        os.getenv("DISTRIBUTION_BATCH_MAX_RECLAIMS", "3")
    )
    # Above this delivery failure rate (0..1) a completed batch also alerts
    # platform admins, not just the initiator (Phase 3, Slice 8).
    app.config["DISTRIBUTION_FAILURE_ALERT_RATE"] = float(
        os.getenv("DISTRIBUTION_FAILURE_ALERT_RATE", "0.5")
    )
    # Per-channel send-rate ceilings (sends per second; 0 = unlimited). Paces
    # outbound sends to stay within provider quotas (Phase 4, Slice 2). Set these
    # at (provider limit / number of worker processes).
    app.config["RATE_LIMIT_SMS_PER_SEC"] = float(os.getenv("RATE_LIMIT_SMS_PER_SEC", "0"))
    app.config["RATE_LIMIT_WHATSAPP_PER_SEC"] = float(
        os.getenv("RATE_LIMIT_WHATSAPP_PER_SEC", "0")
    )
    app.config["RATE_LIMIT_EMAIL_PER_SEC"] = float(
        os.getenv("RATE_LIMIT_EMAIL_PER_SEC", "0")
    )
    # SLA thresholds + alerting (Phase 4, Slice 6). A batch not finished within
    # SLA_BATCH_MINUTES of when it should run, or a failure rate over
    # SLA_FAILURE_RATE across the recent window (with at least SLA_MIN_VOLUME
    # deliveries), is a breach. SLA_DELIVERY_CONFIRM_HOURS (0 = off) breaches on
    # sent messages with no delivery receipt after that long. The worker
    # re-checks every SLA_CHECK_INTERVAL_SECONDS and alerts platform admins at
    # most once per SLA_ALERT_COOLDOWN_SECONDS per breach type.
    app.config["SLA_BATCH_MINUTES"] = int(os.getenv("SLA_BATCH_MINUTES", "30"))
    app.config["SLA_FAILURE_RATE"] = float(os.getenv("SLA_FAILURE_RATE", "0.2"))
    app.config["SLA_MIN_VOLUME"] = int(os.getenv("SLA_MIN_VOLUME", "20"))
    app.config["SLA_WINDOW_HOURS"] = int(os.getenv("SLA_WINDOW_HOURS", "24"))
    app.config["SLA_DELIVERY_CONFIRM_HOURS"] = int(
        os.getenv("SLA_DELIVERY_CONFIRM_HOURS", "0")
    )
    # Minutes an `unknown` send (may have gone out) can stay unsettled before
    # platform admins are alerted; 0 turns the check off.
    app.config["SLA_UNKNOWN_MINUTES"] = int(os.getenv("SLA_UNKNOWN_MINUTES", "30"))
    app.config["SLA_CHECK_INTERVAL_SECONDS"] = int(
        os.getenv("SLA_CHECK_INTERVAL_SECONDS", "300")
    )
    app.config["SLA_ALERT_COOLDOWN_SECONDS"] = int(
        os.getenv("SLA_ALERT_COOLDOWN_SECONDS", "3600")
    )

    os.makedirs(app.instance_path, exist_ok=True)
    os.makedirs(app.config["EXPORT_FOLDER"], exist_ok=True)
    os.makedirs(app.config["IMPORT_SESSION_FOLDER"], exist_ok=True)
    if app.config["STORAGE_BACKEND"] == "local":
        os.makedirs(app.config["STORAGE_ROOT"], exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)
    migrate.init_app(app, db)
    # Global CSRF protection (Flask-WTF). Every mutating request must carry a
    # session-bound token — in a hidden form field (auto-injected client-side) or
    # the X-CSRFToken header (htmx / fetch). Disabled only for the test suite
    # (WTF_CSRF_ENABLED=false, set in tests/__init__.py); the provider webhooks are
    # exempted below because they authenticate via HMAC/shared secret, not a
    # browser session.
    app.config["WTF_CSRF_ENABLED"] = (
        os.getenv("WTF_CSRF_ENABLED", "true").lower() == "true"
    )
    csrf.init_app(app)
    app.jinja_env.filters["cedis"] = format_ghana_cedis
    app.jinja_env.filters["role_label"] = format_role_label
    app.jinja_env.filters["duration"] = format_duration
    app.jinja_env.filters["relative"] = format_relative
    app.jinja_env.filters["filesize"] = format_file_size
    # Greet any user by name: {{ some_user|display_name }}. The *current* user's
    # name is also injected as `user_display_name` (see inject_user_greeting).
    app.jinja_env.filters["display_name"] = resolve_display_name

    # Operator capability predicates as template globals — one source of truth
    # (app/permissions.py) for nav/action gating, replacing inline role lists.
    from app.permissions import (
        can_approve_run,
        can_bulk_approve_reject,
        can_calculate_run,
        can_delete_employee,
        can_delete_run,
        can_distribute_run,
        can_edit_run_figures,
        can_import_payroll,
        can_manage_clients,
        can_manage_statutory,
        can_manage_wage_rates,
        can_maintain_roster,
        can_manage_branding,
        can_manage_company_team,
        can_manage_team,
        can_mark_run_processed,
        can_use_raw_engine,
        can_view_platform_ops,
        can_operate_payroll,
        can_record_expenses,
        can_reject_run,
        can_submit_run_for_approval,
        can_view_audit,
    )

    from app.payroll_status import (
        run_progress,
        status_badge_class,
        status_progress,
        status_tone,
    )
    from app.risk import risk_badge
    from app.distribution.service import retry_state as delivery_retry_state
    from app.distribution.channels import (
        delivery_is_simulated,
        simulated_channel_labels,
    )
    from app.distribution.demo import is_demo_company

    app.jinja_env.globals.update(
        # Whether payslip "delivery" is still the console no-op. A console send
        # reports success, so without this the status screens show "Sent" for
        # messages that never left the system — the distribution surfaces gate an
        # honest disclosure on it.
        delivery_is_simulated=delivery_is_simulated,
        simulated_channel_labels=simulated_channel_labels,
        # A demo workspace company (app.demo_workspace): its payslips are never
        # really sent, whatever providers are live, and the screens say so.
        is_demo_company=is_demo_company,
        # Risk-gate verdict badge (label + semantic tone) from the run's persisted
        # risk_status — one mapping in app/risk.py for the operator run page and
        # the tenant portal, so a released run stops reading as held in both.
        risk_badge=risk_badge,
        # Per-delivery retry position (attempts, retries remaining, final-failure)
        # for the distribution status tables — one source of truth, Phase 3 Slice 3.
        delivery_retry_state=delivery_retry_state,
        # Lifecycle progress (presentation) — a status-derived stepper + status
        # pill, reused across the operator dashboard, runs list, and run detail.
        run_progress=run_progress,
        status_badge_class=status_badge_class,
        # The status CELL's two inputs: a shell-independent tone, and where the
        # run stands on the path that actually applies to it. Both derive from
        # the same lifecycle_steps run_progress returns, so the pill, the bar and
        # the stepper on the detail page can never tell three different stories.
        status_tone=status_tone,
        status_progress=status_progress,
        can_operate_payroll=can_operate_payroll,
        can_maintain_roster=can_maintain_roster,
        can_view_audit=can_view_audit,
        can_manage_statutory=can_manage_statutory,
        # Payroll-run lifecycle gates (role x run-status), used by
        # payroll_detail.html in place of inline role/status expressions.
        can_calculate_run=can_calculate_run,
        can_edit_run_figures=can_edit_run_figures,
        can_submit_run_for_approval=can_submit_run_for_approval,
        can_approve_run=can_approve_run,
        can_reject_run=can_reject_run,
        can_bulk_approve_reject=can_bulk_approve_reject,
        can_mark_run_processed=can_mark_run_processed,
        can_distribute_run=can_distribute_run,
        can_delete_run=can_delete_run,
        # Capability groups that used to be literal role tuples in a decorator —
        # unreadable by a template, which is how route access and the UI drifted
        # apart (Task 1.1). Now both sides call these.
        can_delete_employee=can_delete_employee,
        can_import_payroll=can_import_payroll,
        can_manage_wage_rates=can_manage_wage_rates,
        can_use_raw_engine=can_use_raw_engine,
        can_manage_clients=can_manage_clients,
        can_view_platform_ops=can_view_platform_ops,
        # Tenant-plane capabilities (client portal).
        can_record_expenses=can_record_expenses,
        can_manage_branding=can_manage_branding,
        can_manage_company_team=can_manage_company_team,
        # Bureau staff list (operator plane); templates pair it with current_bureau.
        can_manage_team=can_manage_team,
    )

    from app.access_requests import access_bp
    from app.desktop_licences import licences_bp
    from app.bureaus import bureaus_bp
    from app.demo_page import demo_bp
    from app.desktop_release import desktop_release_bp
    from app.audit import audit_bp
    from app.auth import auth_bp
    from app.client import client_bp
    from app.distribution import distribution_bp, payslip_link_bp
    from app.distribution.webhooks import distribution_webhooks_bp
    from app.employees import employees_bp
    from app.invites import invites_bp
    from app.password_reset import password_reset_bp
    from app.legal import legal_bp
    from app.notifications import notifications_bp
    from app.oversight import oversight_bp
    from app.payroll import payroll_bp
    from app.payslip import payslip_bp
    from app.raw_engine.web import raw_engine_bp
    from app.routes import main_bp
    from app.statutory import statutory_bp
    from app.team import team_bp

    app.register_blueprint(access_bp)
    app.register_blueprint(licences_bp)
    app.register_blueprint(bureaus_bp)
    app.register_blueprint(demo_bp)
    app.register_blueprint(desktop_release_bp)
    app.register_blueprint(invites_bp)
    app.register_blueprint(password_reset_bp)
    app.register_blueprint(legal_bp)
    app.register_blueprint(audit_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(client_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(payroll_bp)
    app.register_blueprint(payslip_bp)
    app.register_blueprint(distribution_bp)
    app.register_blueprint(payslip_link_bp)
    app.register_blueprint(distribution_webhooks_bp)
    # Provider callbacks authenticate via HMAC signature / shared secret and carry
    # no browser session, so CSRF does not apply (and providers can't send a token).
    csrf.exempt(distribution_webhooks_bp)
    app.register_blueprint(employees_bp)
    app.register_blueprint(statutory_bp)
    app.register_blueprint(raw_engine_bp)
    app.register_blueprint(oversight_bp)
    app.register_blueprint(notifications_bp)
    app.register_blueprint(team_bp)
    # Imported everywhere, so migrations and create_all know the tables; the
    # screens stay off a desktop install (see app.licence_pages).
    from app.licence_pages import plans_bp

    if not is_desktop:
        app.register_blueprint(plans_bp)

    # Payroll bureaus: hold a bureau's staff to their own client companies on
    # the operator plane. Deny by default (app/bureau_scope.py).
    from app import bureau_scope

    bureau_scope.register(app)

    # Every change to an employee record lands in the audit trail, whichever
    # route or import made it (app/employee_audit.py).
    from app import employee_audit

    employee_audit.register(db)

    @app.context_processor
    def inject_app_identity():
        # Product-name strings for templates (title, brand, footer attribution).
        # Config-sourced so a rebrand or white-label never touches a template.
        return {
            "app_name": app.config["APP_NAME"],
            "app_brand_name": app.config["APP_BRAND_NAME"],
            "app_short_name": app.config["APP_SHORT_NAME"],
            "app_brand_mark": app.config["APP_BRAND_MARK"],
            "app_tagline": app.config["APP_TAGLINE"],
            "company_name": app.config["COMPANY_NAME"],
            "support_email": app.config["SUPPORT_EMAIL"],
            "company_address": app.config["COMPANY_ADDRESS"],
        }

    @app.context_processor
    def inject_season():
        # The seasonal look and its greeting (app/season.py). Read per request,
        # so it starts and ends on its own date without a deploy or a restart.
        from app.season import current_season, greeting

        season = current_season(app.config["SEASON_THEME"])
        return {"season": season, "season_greeting": greeting(season)}

    @app.context_processor
    def inject_user_greeting():
        # The signed-in user's display name + a ready-made greeting, for the
        # personalised headers in BOTH shells (operator base.html and the tenant
        # portal). One resolution rule (resolve_display_name) means the operator
        # app and the company portal always greet the same person the same way.
        # Never raises — this renders on the error pages too.
        from flask_login import current_user

        try:
            name = resolve_display_name(current_user)
        except Exception:  # noqa: BLE001 - context processors must never raise
            name = ""
        short, initials = account_label(name)
        return {
            "user_display_name": name,
            "user_greeting": f"Welcome, {name}" if name else "Welcome",
            "user_short_name": short,
            "user_initials": initials,
        }

    @app.context_processor
    def inject_current_role():
        # `role` in every template, so a conditional never reaches for
        # current_user.role itself. Three templates already opened with a
        # {% set role = current_user.role %} line; hoisting it here makes the
        # convention universal and makes "no role literal in a template" a rule
        # a grep can actually enforce (Phase 7, Task 7.3). Predicates still take
        # the role string, so a template asks can_x(role, ...) — the same call
        # the route makes. Never raises: this renders on the login/error pages,
        # where there is no authenticated user.
        from flask_login import current_user

        try:
            return {"role": current_user.role if current_user.is_authenticated else None}
        except Exception:  # noqa: BLE001 - context processors must never raise
            return {"role": None}

    @app.context_processor
    def inject_notification_count():
        # Unread badge for both plane navbars. Never raise from a context
        # processor (it renders on the error page too) — fail soft to 0.
        try:
            from app.notifications import unread_count

            return {"notif_unread": unread_count()}
        except Exception:  # noqa: BLE001
            db.session.rollback()
            return {"notif_unread": 0}

    @app.context_processor
    def inject_licence_notice():
        # One line for a customer's administrator when their licence is ending or
        # has ended. Fails soft, like the badge above: it is on every page.
        from flask_login import current_user

        if app.config["IS_DESKTOP"]:
            return {"licence_notice": None}
        try:
            from app.licence_records import notice_for

            return {"licence_notice": notice_for(current_user)}
        except Exception:  # noqa: BLE001
            db.session.rollback()
            return {"licence_notice": None}

    @app.context_processor
    def inject_navigation():
        # The operator navigation, declared in app/navigation.py. Active state
        # comes from the request's own blueprint rather than a path.startswith()
        # test per link, so adding a route needs no template edit (Task 3.2). The
        # per-client list this replaced queried every client on every page —
        # including the branded 500 page, where a dead DB connection made the
        # error handler re-error. Nothing here can raise.
        #
        # Two slot-scoped views as well as the whole list: the top bar draws the
        # primary items centred and the utility ones in its right cluster, and
        # which is which is navigation.py's call, not the template's.
        from app.navigation import (
            active_nav_key,
            primary_nav,
            utility_nav,
            visible_nav,
        )

        return {
            "visible_nav": visible_nav,
            "primary_nav": primary_nav,
            "utility_nav": utility_nav,
            "active_nav": active_nav_key(request.endpoint, request.blueprint),
        }

    # --- Security response headers (applied to every response) ---------------
    # Previously only one route set one header (the receipt download's nosniff,
    # in app/client/expenses.py), so every HTML page shipped with none of these.
    # An after_request is the right home because the guarantee is "no response
    # leaves without them" — a per-blueprint or per-route version is one new
    # route away from being wrong.
    #
    # The CDN hosts below are the ones the base templates actually load
    # (Bootstrap + icons from jsdelivr, Font Awesome from cdnjs, Google Fonts);
    # anything else is refused, which is most of the value here.
    _CSP = "; ".join([
        "default-src 'self'",
        # 'unsafe-inline' is required, not preferred: the templates carry inline
        # <script> blocks and ~10 on*= handlers. A nonce would cover the blocks
        # but NOT the inline handlers, so dropping it means rewriting those
        # first — a template refactor, deliberately not bundled into a header
        # change. Even so this still blocks script from any unlisted origin.
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com",
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net "
        "https://cdnjs.cloudflare.com https://fonts.googleapis.com",
        "font-src 'self' data: https://fonts.gstatic.com https://cdn.jsdelivr.net "
        "https://cdnjs.cloudflare.com",
        "img-src 'self' data:",
        "connect-src 'self'",
        # No object/embed anywhere in the app, and nothing may frame us — this is
        # the modern half of the X-Frame-Options pair set below.
        "object-src 'none'",
        "frame-ancestors 'none'",
        # Stops an injected <base> redirecting every relative URL, and stops a
        # form posting credentials to someone else's host.
        "base-uri 'self'",
        "form-action 'self'",
    ])

    @app.after_request
    def set_security_headers(response):
        # setdefault, not assignment: a route that has deliberately set one of
        # these for its own content keeps its value. That is what preserves the
        # receipt download's explicit nosniff rather than silently overriding it.
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Referrer-Policy", "strict-origin-when-cross-origin"
        )
        response.headers.setdefault("Content-Security-Policy", _CSP)
        # HSTS only in production, and only ever over HTTPS. Sending it from a
        # plain-HTTP dev server would pin localhost to HTTPS in the developer's
        # browser — a self-inflicted outage that survives clearing the cache.
        if is_production and request.is_secure:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response

    # Branded error pages (A4). DEBUG is False under gunicorn in production (it
    # imports run:app, so app.run(debug=...) never executes), which is what lets
    # these handlers run instead of leaking a stack trace.
    def _render_error(operator_template, code, **context):
        """Render an error page in the shell the signed-in user actually lives in.

        errors/404.html and errors/500.html extend the operator base, so a
        tenant who mistyped a URL inside /company was handed the operator shell:
        no company identity at all, a sidebar offering "Client Companies", and a
        Return to Dashboard button pointing at /dashboard — a page a tenant is
        immediately bounced out of. On the tenant plane the error renders in the
        tenant's own shell instead.

        Falls back to the operator template on ANY failure. The tenant shell
        needs a ClientCompany row, and an error handler that re-errors while
        rendering leaves the user with a bare stack trace — the exact failure
        the per-client sidebar caused on the branded 500 page once already.
        """
        from app.models import ClientCompany
        from app.tenancy import active_tenant_id

        try:
            tenant_id = active_tenant_id()
            if tenant_id is not None:
                company = db.session.get(ClientCompany, tenant_id)
                if company is not None:
                    return render_template(
                        "errors/tenant.html", code=code, company=company, **context
                    )
        except Exception:  # noqa: BLE001 - an error handler may never raise
            db.session.rollback()
        return render_template(operator_template)

    @app.errorhandler(404)
    def handle_not_found(error):
        return _render_error(
            "errors/404.html",
            404,
            heading="Page not found",
            state_title="We couldn't find that page (404).",
            detail="The address may be mistyped, or the item was moved or removed. Nothing was changed.",
        ), 404

    @app.errorhandler(413)
    def handle_payload_too_large(error):
        """A body over MAX_CONTENT_LENGTH — Werkzeug aborts before any view runs.

        Receipts have their own 10 MB check that produces a field-level message,
        but it can only run on a request that was read. Anything larger than the
        global ceiling dies here instead, so it needs its own explanation rather
        than Werkzeug's bare 413.
        """
        db.session.rollback()
        limit_mb = app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
        flash(
            f"That upload is too large. Files must be under {limit_mb} MB.",
            "danger",
        )
        # Back to where they were, with the flash, rather than an error page:
        # the fix is picking a smaller file, and the form is where they do it.
        return redirect(request.referrer or url_for("main.dashboard")), 413

    @app.errorhandler(500)
    def handle_server_error(error):
        # A failed request may have left the session mid-transaction; roll it back
        # so rendering the error page (and the next request) starts clean.
        db.session.rollback()
        return _render_error(
            "errors/500.html",
            500,
            heading="Something went wrong",
            state_title="Something went wrong on our end (500).",
            detail=(
                "Your last action may not have completed. Please try again in a "
                "moment — if it keeps happening, let our team know."
            ),
        ), 500

    @app.cli.command("init-db")
    def init_db_command():
        """Create/upgrade tables and seed starter users/clients without wiping data."""
        initialize_database(app)
        print("Database initialized.")

    @app.cli.command("demo-reset")
    @click.option(
        "--yes",
        is_flag=True,
        help="Confirm the destructive reset. Without it the command only reports.",
    )
    @click.option(
        "--months",
        default=None,
        type=int,
        help="Months of payroll history to build (default 6).",
    )
    def demo_reset_command(yes, months):
        """Rebuild the demonstration dataset (DESTRUCTIVE).

        Deletes every client company that is not a professional demo tenant —
        with all of its employees, payroll runs, expenses, notifications and
        audit entries — removes obsolete platform logins, then repopulates the
        two demo tenants with several months of realistic payroll history.

        Refuses to run in production, and does nothing at all without --yes, so
        it can be inspected before it is trusted.
        """
        from app.demo_data import DEFAULT_MONTHS, DEMO_COMPANIES, reset_demo_data
        from app.models import ClientCompany

        if app.config.get("IS_PRODUCTION"):
            raise click.ClickException(
                "demo-reset refuses to run against a production deployment."
            )

        with app.app_context():
            keep = ", ".join(spec["name"] for spec in DEMO_COMPANIES)
            doomed = [
                company.name
                for company in ClientCompany.query.order_by(ClientCompany.name).all()
                if company.name not in {spec["name"] for spec in DEMO_COMPANIES}
            ]
            if not yes:
                click.echo("demo-reset would:")
                click.echo(f"  keep and rebuild : {keep}")
                click.echo(
                    "  delete entirely  : "
                    + (", ".join(doomed) if doomed else "(no other companies)")
                )
                click.echo("\nRe-run with --yes to apply.")
                return

            try:
                summary = reset_demo_data(months=months or DEFAULT_MONTHS)
            except Exception:
                db.session.rollback()
                raise

            for name in summary["removed_companies"]:
                click.echo(f"removed company: {name}")
            for email in summary["removed_users"]:
                click.echo(f"removed login:   {email}")
            for row in summary["companies"]:
                click.echo(
                    f"rebuilt {row['name']} ({row['code']}): "
                    f"{row['employees']} employees, {row['runs']} payroll runs, "
                    f"net payroll {row['payroll_total']:,.2f}"
                )
            click.echo("Demo reset complete.")

    # Opt-in development corpus (dozens of clients, a 400-worker run) — kept out
    # of SEED_DEMO_DATA so the demo fixture the test suite pins stays untouched.
    from app.seed_scale import register_cli as register_seed_scale_cli

    register_seed_scale_cli(app)

    @app.cli.command("distribution-worker")
    @click.option("--once", is_flag=True, help="Process the queue once and exit (cron mode).")
    def distribution_worker_command(once):
        """Run the payslip distribution queue worker as a dedicated process.

        For a deployment with a dedicated worker service — run this instead of
        (or alongside) the in-process thread, and set DISTRIBUTION_WORKER_INLINE=false
        on the web service so only this process sends. Handles SIGTERM/SIGINT for a
        graceful shutdown (finishes the current poll, then exits), so a deploy
        restart never interrupts a send mid-flight. With --once it does a single
        drain and exits (for a cron/scheduled-job platform).
        """
        import signal
        import threading

        from app.distribution.queue import default_worker_name, drain_once, run_worker

        if once:
            processed = drain_once()
            print(f"Distribution worker drained once ({'work done' if processed else 'idle'}).")
            return

        stop_event = threading.Event()

        def _graceful(signum, _frame):
            print(f"Received signal {signum} — shutting down after the current poll…")
            stop_event.set()

        signal.signal(signal.SIGTERM, _graceful)
        signal.signal(signal.SIGINT, _graceful)

        name = default_worker_name()
        print(f"Distribution worker '{name}' started — polling for queued batches.")
        try:
            run_worker(
                poll_interval=app.config["DISTRIBUTION_WORKER_POLL_INTERVAL"],
                stop_event=stop_event,
                worker_name=name,
            )
        except KeyboardInterrupt:
            pass
        print("Distribution worker stopped.")

    # Configure all ORM mappers once, now, single-threaded — before the inline
    # distribution-worker thread starts or the first web request is served.
    #
    # In production AUTO_INIT_DB is off (schema is owned by Alembic migrations),
    # so db.create_all() never runs at boot and SQLAlchemy would otherwise
    # configure its mappers lazily, on the first ORM query. Under gunicorn's
    # worker threads plus the background distribution-worker thread, two threads
    # then race that lazy configuration: one can observe a relationship property
    # before its do_init() has assigned `.strategy`, which surfaces as
    # "AttributeError: strategy" during query compilation and 500s every page
    # that touches the ORM (seen on /payroll/runs and /dashboard). Forcing
    # configuration here closes that race without changing any query or loader
    # option — the Phase 5 eager loads stay exactly as they are.
    from app import models as _models  # noqa: F401 - ensure all mappers registered
    from sqlalchemy.orm import configure_mappers

    configure_mappers()

    _auto_init_db = os.getenv("AUTO_INIT_DB", "true").lower() == "true"
    # Desktop owns its schema through Alembic, exactly as production does, and
    # must never take this path — because initialize_database seeds as well as
    # creates. seed_default_data() is NOT gated by SEED_DEMO_DATA: it always
    # writes the seven platform logins (admin@payrolla.com and friends, all on
    # the same published DEMO_PASSWORD), two demo companies and six tenant
    # logins. Production escapes that only by convention — it happens to set
    # AUTO_INIT_DB=false. A desktop build shipped to a firm with those rows in
    # it would be shipping known credentials into a customer's database, so
    # here the convention is an assertion instead.
    if is_desktop and _auto_init_db:
        raise RuntimeError(
            "AUTO_INIT_DB must be false on a desktop install — schema is owned "
            "by Alembic (flask db upgrade), and the boot seed would write the "
            "demo platform roster and its published password into the firm's "
            "own database."
        )
    if _auto_init_db:
        initialize_database(app)

    if app.config["DISTRIBUTION_WORKER_INLINE"] and (
        not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    ):
        _start_inline_distribution_worker(app)

    return app


def _start_inline_distribution_worker(app):
    """Poll the distribution queue on a background thread inside the web process.

    Guarded by the caller against Werkzeug's debug-reloader parent process, so this
    starts exactly once per running app instance.
    """
    from app.distribution.queue import INLINE_WORKER_NAME, run_worker

    # A distinct heartbeat name so an inline (web) worker and a separate worker
    # process don't overwrite each other's row — distinct by ROLE, not by host.
    # It used to include socket.gethostname(), which on Render changes with every
    # deploy, so the "upsert one row per worker" design silently became "insert a
    # new row per release" and the table grew without bound.
    inline_name = INLINE_WORKER_NAME

    def _target():
        with app.app_context():
            run_worker(
                poll_interval=app.config["DISTRIBUTION_WORKER_POLL_INTERVAL"],
                worker_name=inline_name,
            )

    threading.Thread(target=_target, name="distribution-worker", daemon=True).start()


def initialize_database(app):
    with app.app_context():
        for attempt in range(1, 6):
            try:
                db.create_all()
                break
            except Exception as exc:
                if attempt == 5:
                    app.logger.exception("Database initialization failed after 5 attempts.")
                    raise
                app.logger.warning(
                    "Database not ready yet during startup attempt %s/5: %s",
                    attempt,
                    exc,
                )
                time.sleep(2)
        from app.seed import seed_default_data

        seed_default_data()


@login_manager.user_loader
def load_user(user_id):
    from app.models import User

    user = db.session.get(User, int(user_id))
    # A login removed from its team (app.team) is signed out on its next request,
    # not when its session cookie happens to expire.
    if user is not None and user.disabled_at is not None:
        return None
    # Nor does a session outlive the password it was opened with. One from before
    # this check carries no mark; it is left to expire within its eight hours.
    if user is not None:
        from app.auth import session_mark

        mark = session.get("password_mark")
        if mark is not None and mark != session_mark(user):
            return None
    return user


@user_logged_in.connect
def _remember_password_mark(_app, user, **_extra):
    # A signal rather than a line in login(): accepting an invite signs in too.
    from app.auth import session_mark

    session["password_mark"] = session_mark(user)
