"""Club Manager policy for Django OAuth Toolkit."""

import hashlib
import re
from urllib.parse import parse_qsl, urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Q
from oauth2_provider.models import AccessToken, Application, Grant
from oauth2_provider.oauth2_validators import OAuth2Validator

from accounts.models import OAuthClientScopeAllowance
from oauth2_provider.validators import AllowedURIValidator
from oauthlib.oauth2 import WebApplicationServer
from oauthlib.oauth2.rfc6749 import errors
from oauth2_provider.validators import AllowedURIValidator
from oauthlib.oauth2 import WebApplicationServer
from oauthlib.oauth2.rfc6749 import errors


S256_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
PKCE_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
OAUTH_RESPONSE_PARAMS = {"code", "error", "error_description", "error_uri", "state", "iss"}

# Scopes this provider issues. ``identity`` is the base contract every
# client receives; the other scopes are optional and must be allowed per
# client in the Django admin before they can be requested or consented.
KNOWN_SCOPES = ("identity", "officer_status", "memberships")

SCOPE_DISCLOSURES = {
    "identity": (
        "Your Club Manager account ID",
        "so the application can recognize your account.",
    ),
    "officer_status": (
        "Whether you are an officer, project manager, or team lead in Club Manager",
        "so the application can adapt to your role.",
    ),
    "memberships": (
        "The projects and teams you belong to in Club Manager",
        "so the application can show your current memberships.",
    ),
}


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


def allowed_scopes_for(client):
    """Scopes a client is allowed to request: identity plus admin allowances."""
    scopes = {"identity"}
    try:
        allowance = client.oauthclientscopeallowance
    except OAuthClientScopeAllowance.DoesNotExist:
        return scopes
    if allowance.allow_officer_status:
        scopes.add("officer_status")
    if allowance.allow_memberships:
        scopes.add("memberships")
    return scopes


def enforce_authorization_policy(request):
    if request.response_type != "code":
        raise errors.UnsupportedResponseTypeError(request=request)
    if request.code_challenge_method != "S256" or not S256_CHALLENGE.fullmatch(request.code_challenge or ""):
        raise errors.InvalidRequestError(description="A valid S256 code challenge is required.", request=request)
    requested = set(request.scopes or [])
    allowed = allowed_scopes_for(request.client)
    if "identity" not in requested or not requested.issubset(allowed):
        raise errors.InvalidScopeError(description="Request only allowed, known scopes.", request=request)
    if getattr(request, "resource", None):
        raise errors.InvalidRequestError(description="Resource indicators are not supported.", request=request)
    return {}


def scope_disclosures(scopes):
    """Human-readable disclosure pairs for the consent page, in requested order."""
    if isinstance(scopes, str):
        scopes = scopes.split()
    return [(name, SCOPE_DISCLOSURES[name]) for name in scopes if name in SCOPE_DISCLOSURES]


def user_officer_status(user):
    """Repo semantics: officer is global (superuser); PM and lead are assignments."""
    from projects.models import Project, Team

    return {
        "is_officer": user.is_superuser,
        "is_project_manager": Project.objects.filter(managers=user).exists(),
        "is_team_lead": Team.objects.filter(leads=user).exists(),
    }


def user_memberships(user):
    """Project manager and direct team member/lead assignments, without inference."""
    from projects.models import Project, Team

    result = []
    seen = set()
    for project in Project.objects.filter(managers=user).order_by("name"):
        key = ("project", project.pk)
        if key not in seen:
            seen.add(key)
            result.append({"type": "project", "id": project.pk, "name": project.name, "role": "manager"})
    for team in (
        Team.objects.select_related("project").filter(Q(members=user) | Q(leads=user)).order_by("project__name", "name")
    ):
        key = ("team", team.pk)
        if key in seen:
            continue
        seen.add(key)
        role = "lead" if team.leads.filter(pk=user.pk).exists() else "member"
        result.append(
            {
                "type": "team",
                "id": team.pk,
                "name": team.name,
                "role": role,
                "project": team.project.name,
                "project_id": team.project_id,
            }
        )
    return result


def token_from_request(request):
    """
    Return the AccessToken for the Bearer credential on the request, or None.

    DOT's bearer validation attaches the token to oauthlib's internal request,
    not to Django's request, so the resource view looks it up here from the
    Authorization header using the same checksum DOT stores.
    """
    authorization = request.headers.get("Authorization", "")
    if not authorization.lower().startswith("bearer "):
        return None
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        return None
    token_checksum = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return AccessToken.objects.filter(token_checksum=token_checksum).first()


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
