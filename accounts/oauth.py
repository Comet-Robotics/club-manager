"""Club Manager policy for Django OAuth Toolkit."""

import re
from urllib.parse import parse_qsl, urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from oauth2_provider.models import Application, Grant
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauth2_provider.validators import AllowedURIValidator
from oauthlib.oauth2 import WebApplicationServer
from oauthlib.oauth2.rfc6749 import errors


S256_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
PKCE_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
OAUTH_RESPONSE_PARAMS = {"code", "error", "error_description", "error_uri", "state", "iss"}


def redirect_scheme(uri: str) -> str:
    """Allow HTTPS, or a fixed IPv4 loopback callback in local debug mode."""
    if not re.fullmatch(r"[\x21-\x7e]+", uri) or "\\" in uri:
        raise ValidationError("Enter a single, URL-encoded redirect URI.")
    try:
        parts = urlsplit(uri)
        if parts.username is not None or parts.password is not None:
            raise ValidationError("The redirect URI cannot contain credentials.")
        schemes = {"https"}
        if settings.DEBUG and parts.hostname == "127.0.0.1":
            schemes.add("http")
        AllowedURIValidator(schemes, "redirect URI", allow_path=True, allow_query=True)(uri)
        if OAUTH_RESPONSE_PARAMS.intersection(key for key, _ in parse_qsl(parts.query)):
            raise ValidationError("The redirect URI cannot contain OAuth response parameters.")
    except ValueError as exc:
        raise ValidationError("Enter a valid redirect URI.") from exc
    return parts.scheme


def enforce_authorization_policy(request):
    if request.response_type != "code":
        raise errors.UnsupportedResponseTypeError(request=request)
    if request.code_challenge_method != "S256" or not S256_CHALLENGE.fullmatch(request.code_challenge or ""):
        raise errors.InvalidRequestError(description="A valid S256 code challenge is required.", request=request)
    if request.scopes != ["identity"]:
        raise errors.InvalidScopeError(description="Request exactly the identity scope.", request=request)
    if getattr(request, "resource", None):
        raise errors.InvalidRequestError(description="Resource indicators are not supported.", request=request)
    return {}


class IdentityServer(WebApplicationServer):
    def __init__(self, request_validator, **kwargs):
        super().__init__(request_validator, **kwargs)
        self.auth_grant.refresh_token = False
        self.grant_types.pop("refresh_token")
        self.auth_grant.custom_validators.pre_auth.append(enforce_authorization_policy)


class IdentityValidator(OAuth2Validator):
    def get_default_redirect_uri(self, client_id, request, *args, **kwargs):
        raise errors.MissingRedirectURIError(request=request)

    def validate_redirect_uri(self, client_id, redirect_uri, request, *args, **kwargs):
        if redirect_uri not in request.client.redirect_uris.split():
            return False
        try:
            redirect_scheme(redirect_uri)
        except ValidationError:
            return False
        return True

    def confirm_redirect_uri(self, client_id, code, redirect_uri, client, request, *args, **kwargs):
        # Require both the original URI and its continued registration.
        return self.validate_redirect_uri(client_id, redirect_uri, request) and super().confirm_redirect_uri(
            client_id, code, redirect_uri, client, request, *args, **kwargs
        )

    def validate_code(self, client_id, code, client, request, *args, **kwargs):
        # Token issuance and consumption run in one transaction. Serialize exchanges
        # for the same grant before DOT validates it and reads its PKCE challenge.
        if not Grant.objects.select_for_update().filter(code=code, application=client).exists():
            return False
        return super().validate_code(client_id, code, client, request, *args, **kwargs) and request.user.is_active

    def validate_client_id(self, client_id, request, *args, **kwargs):
        return super().validate_client_id(client_id, request, *args, **kwargs) and (
            request.client.client_type == Application.CLIENT_CONFIDENTIAL
            and request.client.authorization_grant_type == Application.GRANT_AUTHORIZATION_CODE
        )

    def authenticate_client_id(self, client_id, request, *args, **kwargs):
        # Only confidential clients can use this provider.
        return False
