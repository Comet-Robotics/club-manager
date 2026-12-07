import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

from django.contrib.auth.hashers import check_password
from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken

from accounts.oauth import redirect_scheme
from clubManager.observability import _before_send


CALLBACK = "https://client.example/callback?from=portal"
VERIFIER = "a" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
CLIENT_SECRET = "test-only-secret-" * 3


class OAuthFixtures(SimpleTestCase):
    def seed(self):
        self.member = User.objects.create_user("member", email="member@example.org", password="test-only-password")
        self.application = Application.objects.create(
            name="Example client",
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=CALLBACK,
            client_secret=CLIENT_SECRET,
        )
        self.client.force_login(self.member)

    def authorization_url(self, **changes):
        params = {
            "response_type": "code",
            "client_id": self.application.client_id,
            "redirect_uri": CALLBACK,
            "scope": "identity",
            "state": "test-state",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
        } | changes
        return f"{reverse('club_oauth:authorize')}?{urlencode(params)}"

    def issue_code(self):
        response = self.client.post(self.authorization_url(), {"decision": "allow"})
        self.assertEqual(response.status_code, 302)
        return parse_qs(urlsplit(response["Location"]).query)["code"][0]

    def exchange(self, code, client=None, application=None, secret=CLIENT_SECRET, **changes):
        application = application or self.application
        basic = base64.b64encode(f"{application.client_id}:{secret}".encode()).decode()
        params = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "code_verifier": VERIFIER,
        } | changes
        return (client or self.client).post(
            reverse("club_oauth:token"),
            urlencode(params),
            content_type="application/x-www-form-urlencoded",
            HTTP_AUTHORIZATION=f"Basic {basic}",
        )


@override_settings(FEATURE_FLAGS={"OAUTH_PROVIDER": True})
class OAuthTests(OAuthFixtures, TestCase):
    def setUp(self):
        self.seed()

    def test_anonymous_authorization_returns_to_existing_login(self):
        url = self.authorization_url()
        response = Client().get(url)
        location = urlsplit(response["Location"])
        self.assertEqual(location.path, reverse("login"))
        self.assertEqual(parse_qs(location.query), {"next": [url]})

    def test_consent_is_csrf_protected_and_denial_issues_no_code(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.member)
        url = self.authorization_url(approval_prompt="auto")
        response = browser.get(url)
        self.assertContains(response, "Connect to Example client?")
        self.assertContains(response, "Club Manager account ID")
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertEqual(browser.post(url, {"decision": "allow"}).status_code, 403)
        token = browser.cookies["csrftoken"].value
        response = browser.post(url, {"decision": "deny", "csrfmiddlewaretoken": token})
        query = parse_qs(urlsplit(response["Location"]).query)
        self.assertEqual(query["error"], ["access_denied"])
        self.assertEqual(query["state"], ["test-state"])
        self.assertIn("iss", query)
        self.assertFalse(Grant.objects.exists())

    def test_code_exchange_and_bearer_identity(self):
        code = self.issue_code()
        response = self.exchange(code)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        token = response.json()
        self.assertEqual(token["scope"], "identity")
        self.assertEqual(token["token_type"], "Bearer")
        self.assertEqual(token["expires_in"], 300)
        self.assertNotIn("refresh_token", token)
        self.assertFalse(RefreshToken.objects.exists())
        self.assertEqual(AccessToken.objects.get().token, "")
        self.assertEqual(self.exchange(code).json()["error"], "invalid_grant")

        identity_url = reverse("club_oauth:identity")
        self.assertEqual(self.client.get(identity_url).status_code, 401)
        auth = {"Authorization": f"Bearer {token['access_token']}"}
        identity = Client().get(identity_url, headers=auth)
        self.assertEqual(identity.json(), {"sub": str(self.member.pk)})
        self.assertIn("no-store", identity["Cache-Control"])
        self.assertEqual(Client().get(identity_url, {"access_token": token["access_token"]}).status_code, 401)
        AccessToken.objects.update(scope="")
        self.assertEqual(Client().get(identity_url, headers=auth).status_code, 403)
        AccessToken.objects.update(scope="identity")
        self.member.is_active = False
        self.member.save(update_fields=["is_active"])
        self.assertEqual(Client().get(identity_url, headers=auth).status_code, 401)

    def test_exact_redirect_required_before_consent_or_error_redirect(self):
        for uri in ("", CALLBACK.replace("from=portal", "from=elsewhere"), CALLBACK + "&more=1", CALLBACK + "#"):
            with self.subTest(uri=uri):
                response = self.client.get(self.authorization_url(redirect_uri=uri))
                self.assertEqual(response.status_code, 400)
                self.assertNotIn("Location", response)
        self.assertEqual(self.client.get(self.authorization_url() + "&client_id=duplicate").status_code, 400)

    def test_authorization_requires_code_s256_and_explicit_identity(self):
        for changes, error in (
            ({"code_challenge_method": "plain"}, "invalid_request"),
            ({"code_challenge": "too-short"}, "invalid_request"),
            ({"scope": ""}, "invalid_scope"),
            ({"scope": "identity email"}, "invalid_scope"),
            ({"response_type": "token"}, "unsupported_response_type"),
        ):
            with self.subTest(changes=changes):
                for response in (
                    self.client.get(self.authorization_url(**changes)),
                    self.client.post(self.authorization_url(**changes), {"decision": "allow"}),
                ):
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(parse_qs(urlsplit(response["Location"]).query)["error"], [error])
        self.assertFalse(Grant.objects.exists())

    def test_token_exchange_checks_pkce_client_and_redirect(self):
        code = self.issue_code()
        other = Application.objects.create(
            name="Other client",
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=CALLBACK,
            client_secret=CLIENT_SECRET,
        )
        for changes in (
            {"secret": "wrong"},
            {"application": other},
            {"redirect_uri": CALLBACK + "&extra=1"},
            {"code_verifier": "b" * 64},
            {"code_verifier": ""},
        ):
            with self.subTest(changes=changes):
                self.assertIn(self.exchange(code, **changes).status_code, (400, 401))
                self.assertFalse(AccessToken.objects.exists())
        self.assertEqual(self.exchange(code).status_code, 200)

    def test_expired_codes_and_tokens_are_rejected(self):
        expired = timezone.now() - timedelta(seconds=1)
        code = self.issue_code()
        Grant.objects.update(expires=expired)
        self.assertEqual(self.exchange(code).json()["error"], "invalid_grant")
        token = self.exchange(self.issue_code()).json()["access_token"]
        AccessToken.objects.update(expires=expired)
        response = Client().get(reverse("club_oauth:identity"), HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(response.status_code, 401)

    def test_other_grants_and_registration_are_unavailable(self):
        for grant_type in (
            "refresh_token",
            "client_credentials",
            "password",
            "urn:ietf:params:oauth:grant-type:device_code",
        ):
            with self.subTest(grant_type=grant_type):
                response = self.exchange("", grant_type=grant_type)
                self.assertEqual(response.json()["error"], "unsupported_grant_type")
        self.assertEqual(self.client.get("/oauth/applications/register/").status_code, 404)

    def test_admin_restricts_registration_to_superusers_and_hashes_secrets(self):
        url = reverse("admin:oauth2_provider_application_add")
        self.member.is_staff = True
        self.member.save(update_fields=["is_staff"])
        self.member.user_permissions.add(
            Permission.objects.get(codename="add_application", content_type__app_label="oauth2_provider")
        )
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(url).status_code, 403)

        operator = User.objects.create_superuser("operator", password="test-only-operator-password")
        self.client.force_login(operator)
        self.assertEqual(self.client.get(url).status_code, 200)
        params = {"name": "New integration", "new_secret": CLIENT_SECRET}
        for uri in (
            "http://client.example/callback",
            "https://*.example.com/callback",
            CALLBACK + "#",
            CALLBACK + "&state=reserved",
        ):
            with self.subTest(uri=uri):
                self.assertEqual(self.client.post(url, params | {"redirect_uris": uri}).status_code, 200)
                self.assertFalse(Application.objects.filter(name=params["name"]).exists())
        response = self.client.post(url, params | {"redirect_uris": CALLBACK})
        self.assertEqual(response.status_code, 302)
        app = Application.objects.get(name=params["name"])
        self.assertTrue(check_password(CLIENT_SECRET, app.client_secret))
        self.assertEqual(app.client_type, Application.CLIENT_CONFIDENTIAL)
        self.assertEqual(app.authorization_grant_type, Application.GRANT_AUTHORIZATION_CODE)
        self.assertFalse(app.skip_authorization)
        change = self.client.get(reverse("admin:oauth2_provider_application_change", args=[app.pk]))
        self.assertNotContains(change, app.client_secret)

    @override_settings(FEATURE_FLAGS={"OAUTH_PROVIDER": False})
    def test_disabled_feature_hides_endpoints_and_admin_direct_links(self):
        self.assertEqual(self.client.get(self.authorization_url()).status_code, 404)
        self.assertEqual(self.exchange("").status_code, 404)
        self.assertEqual(self.client.get(reverse("club_oauth:identity")).status_code, 404)
        self.client.force_login(User.objects.create_superuser("operator", password="test-only-operator-password"))
        self.assertEqual(self.client.get(reverse("admin:oauth2_provider_application_add")).status_code, 403)


@override_settings(FEATURE_FLAGS={"OAUTH_PROVIDER": True})
class ConcurrentExchangeTests(OAuthFixtures, TransactionTestCase):
    def test_a_code_can_only_be_exchanged_once_concurrently(self):
        self.seed()
        code = self.issue_code()

        def exchange_status(_):
            try:
                return self.exchange(code, client=Client()).status_code
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(sorted(executor.map(exchange_status, range(2))), [200, 400])
        self.assertEqual(AccessToken.objects.count(), 1)


class RedirectPolicyTests(SimpleTestCase):
    def test_http_callbacks_require_debug_and_loopback(self):
        callback = "http://127.0.0.1:8001/callback"
        with self.settings(DEBUG=False), self.assertRaises(ValidationError):
            redirect_scheme(callback)
        with self.settings(DEBUG=True):
            self.assertEqual(redirect_scheme(callback), "http")
            with self.assertRaises(ValidationError):
                redirect_scheme("http://client.example/callback")

    def test_oauth_error_reports_drop_request_credentials_and_local_variables(self):
        for path in ("/oauth/token/", "/admin/oauth2_provider/application/add/"):
            with self.subTest(path=path):
                frame = {"function": "post", "vars": {"value": "sensitive"}}
                request = {
                    "url": f"https://club.example{path}?code=sensitive",
                    "method": "POST",
                    "headers": {"Authorization": "sensitive"},
                    "data": {"code_verifier": "sensitive"},
                    "query_string": "code=sensitive",
                }
                event = {"request": request, "exception": {"values": [{"stacktrace": {"frames": [frame]}}]}}
                _before_send(event, None)
                self.assertEqual(request, {"url": f"https://club.example{path}", "method": "POST"})
                self.assertEqual(frame, {"function": "post"})
