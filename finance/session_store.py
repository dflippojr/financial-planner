"""The session store: Django's database store, minus the keys that can't exist.

The session cookie is whatever the browser sends. Every key goes through
_validate_session_key before the store uses it, so a value the app can't have
given out ends here, as no session at all.
"""
import re

from django.contrib.sessions.backends.base import VALID_KEY_CHARS
from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore

# What Django's _get_new_session_key makes: 32 of these characters.
SESSION_KEY = re.compile(f"[{re.escape(VALID_KEY_CHARS)}]{{32}}")


# The name stays SessionStore: it is part of the salt that signs stored
# sessions, so another name would sign every member out.
class SessionStore(DatabaseSessionStore):
    def _validate_session_key(self, key):
        return isinstance(key, str) and SESSION_KEY.fullmatch(key) is not None
