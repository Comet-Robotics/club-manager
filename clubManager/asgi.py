"""
ASGI config for clubManager project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.0/howto/deployment/asgi/
"""

import os

from django.core.asgi import get_asgi_application
from clubManager.observability import sensitive_request_scope

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "clubManager.settings")

django_application = get_asgi_application()


async def application(scope, receive, send):
    headers = dict(scope.get("headers", []))
    with sensitive_request_scope(scope.get("path", ""), headers.get(b"referer", b"").decode("latin-1")):
        await django_application(scope, receive, send)
