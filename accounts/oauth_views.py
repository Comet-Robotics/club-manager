"""The three public endpoints for Club Manager Auth."""

from functools import wraps

from django.conf import settings
from django.db import transaction
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import render
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from oauth2_provider.exceptions import FatalClientError, OAuthToolkitError
from oauth2_provider.http import OAuth2ResponseRedirect
from oauth2_provider.settings import oauth2_settings
from oauth2_provider.views import ScopedProtectedResourceView, TokenView
from oauth2_provider.views.base import BaseAuthorizationView
from oauthlib.common import add_params_to_uri
from oauthlib.oauth2 import AccessDeniedError

from accounts.oauth import (
    PKCE_VERIFIER,
    allowed_scopes_for,
    redirect_scheme,
    scope_disclosures,
    token_from_request,
    user_memberships,
    user_officer_status,
)
from core.models import ServerSettings


def provider_endpoint(view):
    @wraps(view)
    @never_cache
    def wrapped(request, *args, **kwargs):
        if not settings.FEATURE_FLAGS["OAUTH_PROVIDER"]:
            raise Http404
        response = view(request, *args, **kwargs)
        response.setdefault("Referrer-Policy", "no-referrer")
        return response

    return wrapped


class AuthorizeView(BaseAuthorizationView):
    http_method_names = ["get", "post"]

    def oauth_redirect(self, location, redirect_uri):
        return OAuth2ResponseRedirect(location, [redirect_scheme(redirect_uri)])

    def oauth_error(self, error, redirect_uri):
        location = add_params_to_uri(
            redirect_uri,
            [*error.twotuples, ("iss", oauth2_settings.oauth2_authorization_server_issuer(self.request))],
        )
        return self.oauth_redirect(location, redirect_uri)

    def authorize(self, request, decision=None):
        if any(len(values) != 1 for _, values in request.GET.lists()):
            return render(request, "oauth/authorize.html", status=400)
        try:
            scopes, credentials = self.validate_authorization_request(request)
        except FatalClientError:
            return render(request, "oauth/authorize.html", status=400)
        except OAuthToolkitError as exc:
            error = exc.oauthlib_error
            if not error.redirect_uri:
                return render(request, "oauth/authorize.html", status=400)
            return self.oauth_error(error, error.redirect_uri)

        redirect_uri = credentials["redirect_uri"]
        if decision == "deny":
            return self.oauth_error(AccessDeniedError(state=credentials["state"]), redirect_uri)
        if decision == "allow":
            try:
                location, _, _, _ = self.create_authorization_response(
                    request, " ".join(scopes), credentials, allow=True
                )
            except FatalClientError:
                return render(request, "oauth/authorize.html", status=400)
            except OAuthToolkitError as exc:
                return self.oauth_error(exc.oauthlib_error, redirect_uri)
            return self.oauth_redirect(location, redirect_uri)

        application = credentials["request"].client
        response = render(
            request,
            "oauth/authorize.html",
            {
                "application": application,
                "scope_disclosures": scope_disclosures(credentials["request"].scopes),
                "settings": ServerSettings.objects.first(),
            },
        )
        # Preserve the browser's origin on the same-origin consent POST, without
        # sending the authorization URL as a referrer to another origin.
        response["Referrer-Policy"] = "same-origin"
        return response

    def get(self, request, *args, **kwargs):
        return self.authorize(request)

    def post(self, request, *args, **kwargs):
        # OAuth parameters come from the original URL; the form only carries consent.
        decision = request.POST.get("decision")
        if decision not in {"allow", "deny"} or set(request.POST) - {"decision", "csrfmiddlewaretoken"}:
            return HttpResponseBadRequest()
        return self.authorize(request, decision)


class ExchangeTokenView(TokenView):
    @method_decorator(sensitive_post_parameters())
    def post(self, request, *args, **kwargs):
        fields = request.POST
        if request.GET or request.content_type != "application/x-www-form-urlencoded":
            return JsonResponse({"error": "invalid_request"}, status=400)
        if any(len(values) != 1 for _, values in fields.lists()) or set(fields) - {
            "grant_type",
            "code",
            "redirect_uri",
            "code_verifier",
        }:
            return JsonResponse({"error": "invalid_request"}, status=400)
        if fields.get("grant_type") != "authorization_code":
            return JsonResponse({"error": "unsupported_grant_type"}, status=400)
        if not fields.get("redirect_uri") or not PKCE_VERIFIER.fullmatch(fields.get("code_verifier", "")):
            return JsonResponse({"error": "invalid_request"}, status=400)
        if "\0" in fields.get("code", ""):
            return JsonResponse({"error": "invalid_grant"}, status=400)
        with transaction.atomic():
            return super().post(request, *args, **kwargs)


class IdentityView(ScopedProtectedResourceView):
    # Do not fall back to the Django login session or accept tokens in the URL.
    http_method_names = ["get"]
    required_scopes = ["identity"]

    def get(self, request, *args, **kwargs):
        user = request.resource_owner
        if user is None or not user.is_active:
            return self.unauthenticated_response(request)
        return JsonResponse({"sub": str(user.pk)})

    def unauthenticated_response(self, request, oauthlib_request=None):
        details = getattr(oauthlib_request, "oauth2_error", None) or {}
        scope_error = details.get("error") == "insufficient_scope"
        response = JsonResponse(
            {"error": "insufficient_scope" if scope_error else "invalid_token"}, status=403 if scope_error else 401
        )
        response["WWW-Authenticate"] = (
            'Bearer error="insufficient_scope", scope="identity"'
            if scope_error
            else 'Bearer error="invalid_token"'
            if request.headers.get("Authorization")
            else "Bearer"
        )
        return response


class MemberView(ScopedProtectedResourceView):
    """Self-only read of the consenting member, scoped by the granted scopes."""

    http_method_names = ["get"]
    required_scopes = ["identity"]

    def get(self, request, *args, **kwargs):
        user = request.resource_owner
        if user is None or not user.is_active:
            return self.unauthenticated_response(request)
        token = token_from_request(request)
        token_scopes = set(getattr(token, "scopes", []) or []) if token else set()
        effective_scopes = (
            token_scopes & allowed_scopes_for(token.application) if token and token.application else set()
        )
        optional_scopes = {"officer_status", "memberships"}
        if set(request.GET) - {"scope"} or len(request.GET.getlist("scope")) > 1:
            return JsonResponse({"error": "invalid_request"}, status=400)
        if "scope" in request.GET:
            selected = set(request.GET["scope"].split())
            if not selected or not selected <= optional_scopes:
                return JsonResponse({"error": "invalid_request"}, status=400)
            if not selected <= effective_scopes:
                response = JsonResponse({"error": "insufficient_scope"}, status=403)
                response["WWW-Authenticate"] = (
                    f'Bearer error="insufficient_scope", scope="identity {" ".join(sorted(selected))}"'
                )
                return response
        else:
            selected = optional_scopes & effective_scopes
        payload = {"sub": str(user.pk)}
        if "officer_status" in selected:
            payload["officer_status"] = user_officer_status(user)
        if "memberships" in selected:
            payload["memberships"] = user_memberships(user)
        return JsonResponse(payload)

    def unauthenticated_response(self, request, oauthlib_request=None):
        details = getattr(oauthlib_request, "oauth2_error", None) or {}
        scope_error = details.get("error") == "insufficient_scope"
        response = JsonResponse(
            {"error": "insufficient_scope" if scope_error else "invalid_token"}, status=403 if scope_error else 401
        )
        response["WWW-Authenticate"] = (
            'Bearer error="insufficient_scope", scope="identity"'
            if scope_error
            else 'Bearer error="invalid_token"'
            if request.headers.get("Authorization")
            else "Bearer"
        )
        return response
