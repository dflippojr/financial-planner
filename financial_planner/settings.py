import mimetypes
import os
import re
import tempfile
from pathlib import Path

mimetypes.add_type("application/manifest+json", ".webmanifest")

from django.core.exceptions import ImproperlyConfigured

from financial_planner.trusted_proxies import parse_trusted_proxies


BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    raise ImproperlyConfigured("DJANGO_SECRET_KEY must be set.")
DEBUG = os.environ.get("DJANGO_DEBUG", "false").lower() == "true"


def allowed_hosts_from_env(value):
    """Split DJANGO_ALLOWED_HOSTS the same way the container health probe does.

    A wrapped env file can leave a space after `DJANGO_ALLOWED_HOSTS=`. The
    probe strips that space for its Host header; Django must allow the same
    host or the container is reported unhealthy while serving real requests.
    """
    return [host.strip() for host in value.split(",") if host.strip()]


def google_only_sign_in_from_env(value, client_id, client_secret):
    text = (value or "").strip().lower()
    if text not in ("", "true", "false"):
        # A typo must not leave passwords on without anybody noticing.
        raise ImproperlyConfigured("GOOGLE_ONLY_SIGN_IN must be true or false, or left unset.")
    enabled = text == "true"
    if enabled and not (client_id and client_secret):
        raise ImproperlyConfigured(
            "GOOGLE_ONLY_SIGN_IN is on, but GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are not both set: "
            "nobody could sign in."
        )
    return enabled


def positive_int_from_env(name, default=None):
    """A limit or duration: a whole number of at least 1.

    Anything else stops start-up with a message that names the variable but not
    its value. Without a default, unset or empty gives None.
    """
    value = os.environ.get(name, default or "")
    if default is None and not value.strip():
        return None
    try:
        number = int(value)
    except ValueError:
        number = 0  # Refused below, where the ValueError that quotes the value is not chained.
    if number < 1:
        raise ImproperlyConfigured(f"{name} must be at least 1, as a whole number.")
    return number


def git_revision_from_env(value):
    """The first 12 hex digits of the GIT_SHA build arg, or "unknown" if it is not a SHA.

    /health/ reports this, so it must never echo an arbitrary build value.
    """
    sha = value.strip().lower()
    return sha[:12] if re.fullmatch(r"[0-9a-f]{7,40}", sha) else "unknown"


ALLOWED_HOSTS = allowed_hosts_from_env(
    os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1")
)

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    "finance.apps.FinanceConfig",
]

MIDDLEWARE = [
    # First, so that nothing reads a large body before it.
    "finance.middleware.SignedOutBodyLimitMiddleware",
    "finance.middleware.SecurityPolicyHeadersMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Compresses HTML and JSON; WhiteNoise already serves static files gzipped
    # and GZipMiddleware skips responses that carry a Content-Encoding.
    "django.middleware.gzip.GZipMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "finance.middleware.MemberSessionActivityMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "finance.audit_services.AuditWarningMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "finance.middleware.LoginRequiredExceptStaticMiddleware",
]
ROOT_URLCONF = "financial_planner.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "finance.context_processors.google_signin",
                "finance.context_processors.navigation",
                "finance.context_processors.privacy_policy_prompt",
                "finance.context_processors.ai_features",
            ],
        },
    }
]
WSGI_APPLICATION = "financial_planner.wsgi.application"

if os.environ.get("FINANCIAL_PLANNER_TEST_SQLITE") == "1":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / ".test.sqlite3",
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ.get("POSTGRES_DB", "financial_planner"),
            "USER": os.environ.get("POSTGRES_USER", "financial_planner"),
            "PASSWORD": os.environ.get("POSTGRES_PASSWORD", ""),
            "HOST": os.environ.get("POSTGRES_HOST", "localhost"),
            "PORT": os.environ.get("POSTGRES_PORT", "5432"),
            # libpq fails a connection attempt that cannot complete within this
            # many seconds, instead of waiting on the OS default (issue #909).
            "OPTIONS": {"connect_timeout": 5},
        }
    }

LANGUAGE_CODE = "en-us"
# Follow the deployment TZ (also used by the backup and SimpleFIN schedulers).
TIME_ZONE = os.environ.get("TZ") or "America/New_York"
USE_I18N = True
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
WHITENOISE_MIMETYPES = {".webmanifest": "application/manifest+json"}
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
# A cookie that no session can have counts as signed out (finance/session_store.py).
SESSION_ENGINE = "finance.session_store"
SESSION_COOKIE_AGE = positive_int_from_env("DJANGO_SESSION_COOKIE_AGE", str(60 * 60 * 24 * 28))
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_SAVE_EVERY_REQUEST = False
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = os.environ.get("DJANGO_SECURE_COOKIES", "true").lower() == "true"
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# Addresses or CIDRs of the proxies in front of the app (Tailscale Serve, the
# cloudflared connector), plus the literal default-gateway. CF-Connecting-IP,
# or without it the right-most X-Forwarded-For hop, is the client IP only when
# the connection itself comes from one of these; otherwise both headers are
# ignored. Empty trusts no proxy.
TRUSTED_PROXY_IPS = parse_trusted_proxies(os.environ.get("TRUSTED_PROXY_IPS", ""))
SECURE_SSL_REDIRECT = os.environ.get("DJANGO_SECURE_SSL_REDIRECT", "true").lower() == "true"
SECURE_HSTS_SECONDS = int(os.environ.get("DJANGO_SECURE_HSTS_SECONDS", "31536000"))
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = False
CSRF_TRUSTED_ORIGINS = [
    origin for origin in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if origin
]
# Sent by finance.middleware.SecurityPolicyHeadersMiddleware; an empty value sends
# no header. Names map to Django 6's SECURE_CSP when #182 upgrades. Google is in
# form-action because the sign-in form posts to the app, which redirects to Google,
# and browsers check form-action on every redirect of a form submission.
CONTENT_SECURITY_POLICY = os.environ.get(
    "CONTENT_SECURITY_POLICY",
    "default-src 'self'; script-src 'self'; style-src-elem 'self'; "
    "style-src-attr 'unsafe-inline'; img-src 'self' data:; font-src 'self'; "
    "connect-src 'self'; object-src 'none'; base-uri 'self'; "
    "form-action 'self' https://accounts.google.com; frame-ancestors 'none'",
).strip()
PERMISSIONS_POLICY = os.environ.get(
    "PERMISSIONS_POLICY", "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
).strip()

SETUP_CODE = os.environ.get("SETUP_CODE", "")
# File or directory. A directory must contain privacy-policy.md. Empty uses the
# default template shipped in finance/policy/default.md.
PRIVACY_POLICY_PATH = os.environ.get("PRIVACY_POLICY_PATH", "").strip()
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
# Production mode (#792): Google is the only way in. No password is accepted
# at sign-in, confirmation, join, first-run setup or recovery, from loopback
# and the tailnet too. Break-glass is `manage.py break_glass_sign_in`.
GOOGLE_ONLY_SIGN_IN = google_only_sign_in_from_env(
    os.environ.get("GOOGLE_ONLY_SIGN_IN", ""), GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET
)

ACCOUNT_ADAPTER = "finance.allauth_adapters.MemberAccountAdapter"
SOCIALACCOUNT_ADAPTER = "finance.allauth_adapters.MemberSocialAccountAdapter"
ACCOUNT_EMAIL_VERIFICATION = "none"
ACCOUNT_LOGIN_METHODS = {"username"}
# Stored usernames are already normalize_username()'s casefolded output, so
# allauth's password backend matches them exactly. Its default, a
# case-insensitive match, is UPPER() = UPPER() on PostgreSQL, which would let a
# lookalike spelling such as a dotless i (U+0131) sign in as the member
# under a throttle bucket of its own.
ACCOUNT_PRESERVE_USERNAME_CASING = False
ACCOUNT_DEFAULT_HTTP_PROTOCOL = "https" if SECURE_SSL_REDIRECT else "http"
SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_EMAIL_AUTHENTICATION = False
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = False
SOCIALACCOUNT_LOGIN_ON_GET = False
SOCIALACCOUNT_QUERY_EMAIL = True
SOCIALACCOUNT_STORE_TOKENS = False
SOCIALACCOUNT_ONLY = False
SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "SCOPE": ["openid", "email", "profile"],
        "AUTH_PARAMS": {"access_type": "online"},
        "OAUTH_PKCE_ENABLED": True,
        **(
            {
                "APP": {
                    "client_id": GOOGLE_CLIENT_ID,
                    "secret": GOOGLE_CLIENT_SECRET,
                }
            }
            if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET
            else {}
        ),
    }
}
# Days after an account's newest import coverage ends before it is due for import (#428).
IMPORT_DUE_DAYS = int(os.environ.get("IMPORT_DUE_DAYS", "35"))
INVITATION_TTL_HOURS = positive_int_from_env("INVITATION_TTL_HOURS", "48")
LOGIN_FAILURE_LIMIT = positive_int_from_env("LOGIN_FAILURE_LIMIT", "5")
LOGIN_FAILURE_WINDOW_SECONDS = positive_int_from_env("LOGIN_FAILURE_WINDOW_SECONDS", "900")
LOGIN_BLOCK_SECONDS = positive_int_from_env("LOGIN_BLOCK_SECONDS", "900")
# A cap per username, whatever the client address, so rotating addresses can't
# buy unlimited guesses. The block ends with its window to keep any lockout short.
LOGIN_USERNAME_FAILURE_LIMIT = positive_int_from_env("LOGIN_USERNAME_FAILURE_LIMIT", "20")
LOGIN_USERNAME_FAILURE_WINDOW_SECONDS = positive_int_from_env("LOGIN_USERNAME_FAILURE_WINDOW_SECONDS", "900")

# The confirmation step (/reauth/ and passkey confirmations) and account
# recovery count failures on counters of their own, so failed sign-ins can't
# block them. Each limit left unset uses the matching LOGIN_ value.
REAUTH_FAILURE_LIMIT = positive_int_from_env("REAUTH_FAILURE_LIMIT")
REAUTH_FAILURE_WINDOW_SECONDS = positive_int_from_env("REAUTH_FAILURE_WINDOW_SECONDS")
REAUTH_BLOCK_SECONDS = positive_int_from_env("REAUTH_BLOCK_SECONDS")
REAUTH_USERNAME_FAILURE_LIMIT = positive_int_from_env("REAUTH_USERNAME_FAILURE_LIMIT")
REAUTH_USERNAME_FAILURE_WINDOW_SECONDS = positive_int_from_env("REAUTH_USERNAME_FAILURE_WINDOW_SECONDS")
RECOVERY_FAILURE_LIMIT = positive_int_from_env("RECOVERY_FAILURE_LIMIT")
RECOVERY_FAILURE_WINDOW_SECONDS = positive_int_from_env("RECOVERY_FAILURE_WINDOW_SECONDS")
RECOVERY_BLOCK_SECONDS = positive_int_from_env("RECOVERY_BLOCK_SECONDS")
RECOVERY_USERNAME_FAILURE_LIMIT = positive_int_from_env("RECOVERY_USERNAME_FAILURE_LIMIT")
RECOVERY_USERNAME_FAILURE_WINDOW_SECONDS = positive_int_from_env("RECOVERY_USERNAME_FAILURE_WINDOW_SECONDS")
PASSKEY_PENDING_MAX_AGE_SECONDS = positive_int_from_env("PASSKEY_PENDING_MAX_AGE_SECONDS", "300")
REAUTH_WINDOW_SECONDS = positive_int_from_env("REAUTH_WINDOW_SECONDS", "600")
GOOGLE_REAUTH_MAX_AGE_SECONDS = positive_int_from_env("GOOGLE_REAUTH_MAX_AGE_SECONDS", "300")

# Transfer pairing (issue #8). High confidence means each leg has exactly one
# counterpart in the window. Override per household when a window is stored there.
TRANSFER_MATCH_WINDOW_DAYS = int(os.environ.get("TRANSFER_MATCH_WINDOW_DAYS", "5"))

# Receipt images and PDFs. Never place this directory under STATIC_ROOT or a
# public media URL; files are served only through an access-checked view.
RECEIPTS_DIR = os.environ.get(
    "RECEIPTS_DIR",
    str(Path(BASE_DIR) / "data" / "receipts"),
)
RECEIPT_MAX_BYTES = 10 * 1024 * 1024
RECEIPT_MAX_PER_TRANSACTION = 5
RECEIPT_ORPHAN_GRACE_HOURS = int(os.environ.get("RECEIPT_ORPHAN_GRACE_HOURS", "48"))

# Uploaded CSVs are short-lived, private staging data. Keep the default outside
# the repository and allow deployments to place it on an appropriate local disk.
CSV_IMPORT_STAGING_DIR = os.environ.get(
    "CSV_IMPORT_STAGING_DIR",
    str(Path(tempfile.gettempdir()) / "financial-planner-csv-imports"),
)
CSV_IMPORT_STAGE_TTL_SECONDS = max(
    1,
    min(int(os.environ.get("CSV_IMPORT_STAGE_TTL_SECONDS", "3600")), 3600),
)

# Fernet key for SimpleFIN access URLs and AI App tokens. Required to connect
# or sync; collectstatic and other management commands can start without it.
FIELD_ENCRYPTION_KEY = os.environ.get("FIELD_ENCRYPTION_KEY", "").strip()
SIMPLEFIN_SYNC_CRON = os.environ.get("SIMPLEFIN_SYNC_CRON", "30 6 * * *").strip()
SIMPLEFIN_SYNC_MIN_INTERVAL_SECONDS = int(os.environ.get("SIMPLEFIN_SYNC_MIN_INTERVAL_SECONDS", "900"))

# Origins (scheme, host, port) a member may connect as their Agent Harness; every
# harness request is checked against it. Empty disables the harness integration.
AGENT_HARNESS_ALLOWED_ORIGINS = (
    os.environ.get("AGENT_HARNESS_ALLOWED_ORIGINS", "http://host.docker.internal:8100").replace(",", " ").split()
)
AGENT_HARNESS_PROJECT = os.environ.get("AGENT_HARNESS_PROJECT", "financial-planner").strip() or "financial-planner"
AGENT_HARNESS_HOSTED_SESSIONS = os.environ.get("AGENT_HARNESS_HOSTED_SESSIONS", "false").lower() == "true"
AGENT_HARNESS_SESSION_TIMEOUT_SECONDS = int(os.environ.get("AGENT_HARNESS_SESSION_TIMEOUT_SECONDS", "600"))
AGENT_HARNESS_STALE_JOB_MARGIN_SECONDS = int(os.environ.get("AGENT_HARNESS_STALE_JOB_MARGIN_SECONDS", "120"))
AI_LOCAL_QUIET_WINDOW = os.environ.get("AI_LOCAL_QUIET_WINDOW", "22:00-06:00").strip()
AI_JOB_POLL_SECONDS = int(os.environ.get("AI_JOB_POLL_SECONDS", "2"))
AI_JOB_WORKERS = int(os.environ.get("AI_JOB_WORKERS", "3"))
AI_JOB_MAX_ATTEMPTS = int(os.environ.get("AI_JOB_MAX_ATTEMPTS", "5"))
AI_JOB_RESUME_DELAY_SECONDS = int(os.environ.get("AI_JOB_RESUME_DELAY_SECONDS", "300"))
AI_JOB_RESUME_MAX_AGE_SECONDS = int(os.environ.get("AI_JOB_RESUME_MAX_AGE_SECONDS", "86400"))
AI_CHAT_EXPIRE_DAYS = int(os.environ.get("AI_CHAT_EXPIRE_DAYS", "30"))
AI_CHAT_MAX_TURNS = int(os.environ.get("AI_CHAT_MAX_TURNS", "20"))
AI_CHAT_MAX_TOOL_CALLS = int(os.environ.get("AI_CHAT_MAX_TOOL_CALLS", "40"))
# Hard off switch for chat on the local model. The host's "offer the local model for chat" setting decides whether it is offered.
AI_CHAT_LOCAL_ENABLED = os.environ.get("AI_CHAT_LOCAL_ENABLED", "true").lower() == "true"
# The chat lane in the ai-jobs container answers chat turns; web requests never wait on the harness.
AI_CHAT_POLL_SECONDS = float(os.environ.get("AI_CHAT_POLL_SECONDS", "1"))
AI_CHAT_WORKERS = int(os.environ.get("AI_CHAT_WORKERS", "4"))
AI_CHAT_STALE_SECONDS = int(os.environ.get("AI_CHAT_STALE_SECONDS", "60"))
# Per-member fairness on the shared lanes (#306). An unset turn limit defaults to the
# harness session timeout plus the stale-job margin.
AI_CHAT_MAX_PENDING_PER_MEMBER = int(os.environ.get("AI_CHAT_MAX_PENDING_PER_MEMBER", "3"))
AI_CHAT_MAX_CONVERSATIONS = int(os.environ.get("AI_CHAT_MAX_CONVERSATIONS", "50"))
# Chat attachments (#644): CSV, XLSX or PDF files parsed to text at upload and stored
# in the database with their conversation, so every conversation delete removes them.
CHAT_ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024
CHAT_ATTACHMENT_MAX_PER_CONVERSATION = 5
CHAT_ATTACHMENT_PDF_TIMEOUT_SECONDS = int(os.environ.get("CHAT_ATTACHMENT_PDF_TIMEOUT_SECONDS", "15"))
if os.environ.get("AI_CHAT_TURN_MAX_SECONDS"):
    AI_CHAT_TURN_MAX_SECONDS = int(os.environ["AI_CHAT_TURN_MAX_SECONDS"])
AI_JOB_MAX_QUEUED_PER_MEMBER = int(os.environ.get("AI_JOB_MAX_QUEUED_PER_MEMBER", "12"))
AI_SHARED_LOCAL_DAILY_CAP = int(os.environ.get("AI_SHARED_LOCAL_DAILY_CAP", "200"))

# The commit the image was built from, set by the Dockerfile's GIT_SHA build arg.
GIT_REVISION = git_revision_from_env(os.environ.get("GIT_SHA", ""))

# Written by ops/backup/backup.sh and mounted read-only into the app.
BACKUP_STATUS_PATH = os.environ.get("BACKUP_STATUS_PATH", "/backup-health/status").strip() or "/backup-health/status"
OPERATOR_USERNAMES = os.environ.get("OPERATOR_USERNAMES", "").strip()

# Handle uploads in memory only. Django's default handlers write any upload over
# 2.5 MB to a temporary file in /tmp before application code runs, which would put
# a real bank export on disk even though staging itself is memory-backed, and it
# does so at any size. With only the memory handler, a file larger than the
# threshold is dropped instead of written anywhere. The threshold sits above the
# 10 MB receipt cap (and the 12 MB CSV oversize check) so those files still reach
# application code; CSV imports keep a separate 5 MB cap.
FILE_UPLOAD_HANDLERS = ["django.core.files.uploadhandler.MemoryFileUploadHandler"]
FILE_UPLOAD_MAX_MEMORY_SIZE = 13 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 13 * 1024 * 1024
# The largest body the app reads from somebody who is not signed in. Signing in,
# joining, recovery codes and passkey answers take a few KiB.
SIGNED_OUT_MAX_BODY_BYTES = 16 * 1024

# Without this, DEBUG=False sends request errors only to mail_admins and the
# traceback is lost. Errors go to the container's stdout with tracebacks. Logs
# never carry transaction details, raw import rows or secrets: the app logs no
# request data, and the formatter strips App tokens and URL credentials that an
# exception message might quote.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "redacted": {
            "()": "finance.log_redaction.RedactingFormatter",
            "format": "{asctime} {levelname} {name}: {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            # Records from Django's own loggers propagate here at INFO and WARNING.
            "level": "ERROR",
            "formatter": "redacted",
        },
    },
    "root": {"handlers": ["console"], "level": "ERROR"},
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
    },
}

# Optional, operator-configured SMTP for opt-in generic alert notices.
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.environ.get("SMTP_HOST", "")
EMAIL_PORT = int(os.environ.get("SMTP_PORT", "587"))
EMAIL_HOST_USER = os.environ.get("SMTP_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("SMTP_TLS", "true").lower() == "true"
EMAIL_TIMEOUT = 10
DEFAULT_FROM_EMAIL = os.environ.get("SMTP_FROM", "")
ALERT_EMAIL_BASE_URL = os.environ.get("ALERT_EMAIL_BASE_URL", "")

# Optional, operator-configured ntfy server for opt-in push notices. The channel
# is offered only when NTFY_URL is set. "fake" keeps messages in memory (tests).
NTFY_URL = os.environ.get("NTFY_URL", "").strip().rstrip("/")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")
NTFY_TIMEOUT_SECONDS = float(os.environ.get("NTFY_TIMEOUT_SECONDS", "5"))
NTFY_TRANSPORT = os.environ.get("NTFY_TRANSPORT", "http").strip().lower()
if NTFY_TRANSPORT not in ("http", "fake"):
    raise ImproperlyConfigured("NTFY_TRANSPORT must be http or fake.")

# Metadata-only trail; each daily pass deletes at most this many expired rows.
AUDIT_RETENTION_DAYS = max(1, int(os.environ.get("AUDIT_RETENTION_DAYS", "90")))
AUDIT_PURGE_BATCH_SIZE = max(1, int(os.environ.get("AUDIT_PURGE_BATCH_SIZE", "1000")))
