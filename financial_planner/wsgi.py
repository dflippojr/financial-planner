import os

from django.core.wsgi import get_wsgi_application


os.environ.setdefault("DJANGO_SETTINGS_MODULE", "financial_planner.settings")
application = get_wsgi_application()

from finance.middleware import may_upload  # noqa: E402 - it needs Django's settings

# financial_planner/request_worker.py asks this about large requests.
application.may_upload = may_upload  # pyright: ignore[reportAttributeAccessIssue] - an attribute of our own
