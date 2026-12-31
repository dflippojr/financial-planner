"""The real app, whose look at the header of a large request always fails, as when the database refuses a connection."""
from django.db import OperationalError

from financial_planner.wsgi import application as real


def application(environ, start_response):
    return real(environ, start_response)


def may_upload(environ):
    raise OperationalError(f"Synthetic: {environ['PATH_INFO']} {environ.get('HTTP_COOKIE')}")


application.may_upload = may_upload
