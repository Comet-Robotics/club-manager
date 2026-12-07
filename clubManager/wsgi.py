"""
WSGI config for clubManager project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.0/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application
from clubManager.observability import sensitive_request_scope

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "clubManager.settings")

django_application = get_wsgi_application()


def application(environ, start_response):
    # Enter the scope before Django's Sentry integration starts the HTTP span.
    with sensitive_request_scope(environ.get("PATH_INFO", ""), environ.get("HTTP_REFERER", "")):
        return django_application(environ, start_response)
