import re
from pathlib import Path

from django.utils import timezone

from finance.reauth import RECENT_AUTH_METHOD_SESSION_KEY, RECENT_AUTH_SESSION_KEY

COMPOSE_PATH = Path(__file__).resolve().parent.parent / "compose.yml"
# Where a page writes a form token: a form's hidden field, or a data-csrf attribute for its script.
FORM_TOKEN = re.compile(r'((?:name="csrfmiddlewaretoken" value|data-csrf)=")[A-Za-z0-9]{64}(?=")')


def without_form_tokens(page):
    """The page, text or bytes, with every form token blanked and all else kept.

    A token is 64 random letters and digits, so a short marker can turn up in
    one by chance (#1061). Take them out before checking that a marker of a few
    letters or digits is nowhere on a page.
    """
    if isinstance(page, bytes):
        return without_form_tokens(page.decode()).encode()
    return FORM_TOKEN.sub(r"\1", page)


def compose_service(name):
    """The text of one compose.yml service block, from its key to the next service."""
    compose = COMPOSE_PATH.read_text(encoding="utf-8")
    # From the start of a line, so a depends_on entry with the same name is skipped.
    start = re.search(rf"^  {re.escape(name)}:\n", compose, re.M).start()
    following = re.search(r"\n  [a-z][a-z0-9-]*:\n", compose[start + 1 :])
    return compose[start : start + 1 + following.start()] if following else compose[start:]


def stamp_recent_auth(client, method=None):
    """Give the client's session a fresh confirmation.

    method names how it was earned ("password", "passkey", "google", ...).
    Without one the session holds only the time, as sessions stamped before
    the method was recorded do.
    """
    session = client.session
    session[RECENT_AUTH_SESSION_KEY] = timezone.now().timestamp()
    if method is not None:
        session[RECENT_AUTH_METHOD_SESSION_KEY] = method
    session.save()
    return client
