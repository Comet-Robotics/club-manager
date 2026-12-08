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

from accounts.models import OAuthClientScopeAllowance
from accounts.oauth import redirect_scheme
from projects.models import Project, Team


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

    def issue_code(self, scope="identity"):
        response = self.client.post(self.authorization_url(scope=scope), {"decision": "allow"})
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
        self.assertContains(response, "Your Club Manager account number and name")
        self.assertEqual(response["Referrer-Policy"], "same-origin")
        self.assertEqual(browser.post(url, {"decision": "allow"}).status_code, 403)
        token = browser.cookies["csrftoken"].value
        response = browser.post(url, {"decision": "deny", "csrfmiddlewaretoken": token})
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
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
        # The optional-scope inline needs its management form on POST. Prefix
        # matches admin's inline class name: OAuthClientScopeAllowance.
        formset_fields = {
            "oauthclientscopeallowance-TOTAL_FORMS": "0",
            "oauthclientscopeallowance-INITIAL_FORMS": "0",
            "oauthclientscopeallowance-MIN_NUM_FORMS": "0",
            "oauthclientscopeallowance-MAX_NUM_FORMS": "1000",
        }
        for uri in (
            "http://client.example/callback",
            "https://*.example.com/callback",
            CALLBACK + "#",
            CALLBACK + "&state=reserved",
        ):
            with self.subTest(uri=uri):
                self.assertEqual(
                    self.client.post(url, params | {"redirect_uris": uri} | formset_fields).status_code, 200
                )
                self.assertFalse(Application.objects.filter(name=params["name"]).exists())
        response = self.client.post(url, params | {"redirect_uris": CALLBACK} | formset_fields)
        self.assertEqual(response.status_code, 302)
        app = Application.objects.get(name=params["name"])
        self.assertTrue(check_password(CLIENT_SECRET, app.client_secret))
        # A new client starts identity-only: no allowance row until a superuser ticks scopes.
        self.assertFalse(OAuthClientScopeAllowance.objects.filter(application=app).exists())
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


@override_settings(FEATURE_FLAGS={"OAUTH_PROVIDER": True})
class OAuthScopeTests(OAuthFixtures, TestCase):
    """Optional scopes are gated per client and per consent, identity stays the base."""

    def setUp(self):
        self.seed()
        self.officer = User.objects.create_superuser(
            "officer", email="officer@example.org", password="test-only-password"
        )
        self.pm = User.objects.create_user("pm", email="pm@example.org", password="test-only-password")
        self.lead = User.objects.create_user("lead", email="lead@example.org", password="test-only-password")
        self.project = Project.objects.create(name="Test Project")
        self.project.managers.add(self.pm)
        self.team = Team.objects.create(name="Test Team", project=self.project)
        self.team.leads.add(self.lead)
        self.team.members.add(self.member)
        OAuthClientScopeAllowance.objects.create(
            application=self.application,
            allow_officer_status=True,
            allow_memberships=True,
        )

    def authorization_header(self, token):
        return {"HTTP_AUTHORIZATION": f"Bearer {token['access_token']}"}

    def token_for(self, user, scope="identity officer_status"):
        self.client.force_login(user)
        code = self.issue_code(scope=scope)
        return self.exchange(code).json()

    def test_disallowed_scopes_fail_before_consent(self):
        # No allowance row: identity-only client must not be offered officer_status.
        OAuthClientScopeAllowance.objects.filter(application=self.application).delete()
        response = self.client.get(self.authorization_url(scope="identity officer_status"))
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlsplit(response["Location"]).query)
        self.assertEqual(query["error"], ["invalid_scope"])
        self.assertEqual(query["state"], ["test-state"])
        self.assertFalse(Grant.objects.exists())
        self.assertFalse(AccessToken.objects.exists())
        # identity alone still works
        code = self.issue_code(scope="identity")
        self.assertEqual(self.exchange(code).json()["scope"], "identity")

    def test_scope_allowance_row_gates_which_optional_scopes_can_be_requested(self):
        # Allow officer_status only: memberships must fail even though the
        # user would otherwise consent.
        allowance = OAuthClientScopeAllowance.objects.get(application=self.application)
        allowance.allow_memberships = False
        allowance.save(update_fields=["allow_memberships"])
        response = self.client.get(self.authorization_url(scope="identity officer_status memberships"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(response["Location"]).query)["error"], ["invalid_scope"])
        self.assertFalse(Grant.objects.exists())
        # identity officer_status still works
        code = self.issue_code(scope="identity officer_status")
        self.assertEqual(set(self.exchange(code).json()["scope"].split()), {"identity", "officer_status"})

    def test_unknown_scope_is_rejected(self):
        response = self.client.get(self.authorization_url(scope="identity bogus"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(response["Location"]).query)["error"], ["invalid_scope"])

    def test_identity_only_stays_identity_only_without_allowance_row(self):
        OAuthClientScopeAllowance.objects.filter(application=self.application).delete()
        response = self.client.get(self.authorization_url(scope="identity officer_status"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(response["Location"]).query)["error"], ["invalid_scope"])
        # identity alone still works
        code = self.issue_code(scope="identity")
        self.assertEqual(self.exchange(code).json()["scope"], "identity")

    def test_consent_lists_each_requested_scope(self):
        response = self.client.get(self.authorization_url(scope="identity officer_status memberships"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Whether you are an officer, project manager, or team lead in Club Manager")
        self.assertContains(response, "The projects and teams you belong to in Club Manager")

    def test_granted_scopes_are_returned_and_gate_member_data(self):
        code = self.issue_code(scope="identity officer_status memberships")
        response = self.exchange(code)
        self.assertEqual(response.status_code, 200)
        token = response.json()
        self.assertEqual(set(token["scope"].split()), {"identity", "officer_status", "memberships"})

        auth = self.authorization_header(token)
        identity = Client().get(reverse("club_oauth:identity"), **auth)
        self.assertEqual(identity.json(), {"sub": str(self.member.pk)})

        member = Client().get(reverse("club_oauth:member"), **auth)
        self.assertEqual(member.status_code, 200)
        body = member.json()
        self.assertEqual(body["sub"], str(self.member.pk))
        self.assertEqual(
            body["officer_status"],
            {"is_officer": False, "is_project_manager": False, "is_team_lead": False},
        )
        self.assertEqual(
            body["memberships"],
            [
                {
                    "type": "team",
                    "id": self.team.pk,
                    "name": "Test Team",
                    "role": "member",
                    "project": "Test Project",
                    "project_id": self.project.pk,
                }
            ],
        )

    def test_member_endpoint_omits_unconsented_fields(self):
        # identity-only consent: member endpoint returns only sub
        code = self.issue_code(scope="identity")
        token = self.exchange(code).json()
        body = Client().get(reverse("club_oauth:member"), **self.authorization_header(token)).json()
        self.assertEqual(body, {"sub": str(self.member.pk)})

        # officer_status consent: only officer_status is added
        self.client.force_login(self.pm)
        code = self.issue_code(scope="identity officer_status")
        token = self.exchange(code).json()
        body = Client().get(reverse("club_oauth:member"), **self.authorization_header(token)).json()
        self.assertEqual(
            body["officer_status"], {"is_officer": False, "is_project_manager": True, "is_team_lead": False}
        )
        self.assertNotIn("memberships", body)

    def test_member_scope_selection_matrix(self):
        optional = {"officer_status", "memberships"}
        combinations = [set(), {"officer_status"}, {"memberships"}, optional]
        for granted in combinations:
            token = self.token_for(self.member, scope=" ".join(["identity", *sorted(granted)]))
            auth = self.authorization_header(token)
            identity = Client().get(reverse("club_oauth:identity"), **auth)
            self.assertEqual(identity.json(), {"sub": str(self.member.pk)})
            for selected in combinations:
                with self.subTest(granted=granted, selected=selected):
                    params = {"scope": " ".join(sorted(selected))} if selected else {}
                    response = Client().get(reverse("club_oauth:member"), params, **auth)
                    expected = selected if selected else granted
                    if selected and not selected <= granted:
                        self.assertEqual(response.status_code, 403)
                        self.assertEqual(response.json(), {"error": "insufficient_scope"})
                        self.assertIn('error="insufficient_scope"', response["WWW-Authenticate"])
                    else:
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(set(response.json()), {"sub"} | expected)

    def test_member_scope_selection_rejects_invalid_parameters(self):
        token = self.token_for(self.member)
        for query in ("scope=", "scope=identity", "scope=bogus", "scope=memberships&scope=officer_status", "foo=bar"):
            with self.subTest(query=query):
                response = Client().get(f"{reverse('club_oauth:member')}?{query}", **self.authorization_header(token))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"error": "invalid_request"})

    def test_current_allowances_apply_to_existing_tokens_and_do_not_create_consent(self):
        both = self.token_for(self.member, "identity officer_status memberships")
        officer_only = self.token_for(self.member, "identity officer_status")
        identity_only = self.token_for(self.member, "identity")
        allowance = OAuthClientScopeAllowance.objects.get(application=self.application)
        url = reverse("club_oauth:member")

        def check(token, expected):
            auth = self.authorization_header(token)
            self.assertEqual(Client().get(reverse("club_oauth:identity"), **auth).status_code, 200)
            default = Client().get(url, **auth)
            self.assertEqual(default.status_code, 200)
            self.assertEqual(set(default.json()), {"sub"} | expected)
            for requested in ({"officer_status"}, {"memberships"}, {"officer_status", "memberships"}):
                response = Client().get(url, {"scope": " ".join(sorted(requested))}, **auth)
                if requested <= expected:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(set(response.json()), {"sub"} | requested)
                else:
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.json(), {"error": "insufficient_scope"})
                    self.assertIn('error="insufficient_scope"', response["WWW-Authenticate"])

        check(both, {"officer_status", "memberships"})
        allowance.allow_officer_status = False
        allowance.save()
        check(both, {"memberships"})
        check(officer_only, set())
        allowance.allow_memberships = False
        allowance.save()
        check(both, set())
        allowance.allow_officer_status = True
        allowance.allow_memberships = True
        allowance.save()
        check(both, {"officer_status", "memberships"})
        check(officer_only, {"officer_status"})
        check(identity_only, set())
        allowance.delete()
        check(both, set())

    def test_team_parent_and_only_direct_assignments_are_returned(self):
        other = Project.objects.create(name="Other Project")
        other_team = Team.objects.create(name="Other Team", project=other)
        other_team.leads.add(self.member)
        other_team.members.add(self.member)
        self.project.managers.add(self.member)
        managed_team = Team.objects.create(name="Managed Project Team", project=self.project)
        token = self.token_for(self.member, "identity memberships")
        result = (
            Client()
            .get(reverse("club_oauth:member"), {"scope": "memberships"}, **self.authorization_header(token))
            .json()["memberships"]
        )
        by_key = {(item["type"], item["id"]): item for item in result}
        self.assertEqual(by_key[("project", self.project.pk)]["role"], "manager")
        self.assertNotIn(("project", other.pk), by_key)
        self.assertNotIn(("team", managed_team.pk), by_key)
        self.assertEqual(by_key[("team", self.team.pk)]["project_id"], self.project.pk)
        self.assertEqual(by_key[("team", other_team.pk)]["project_id"], other.pk)
        self.assertEqual(by_key[("team", other_team.pk)]["role"], "lead")
        other.name = "Renamed"
        other.save()
        refreshed = (
            Client()
            .get(reverse("club_oauth:member"), {"scope": "memberships"}, **self.authorization_header(token))
            .json()["memberships"]
        )
        team = next(item for item in refreshed if item["type"] == "team" and item["id"] == other_team.pk)
        self.assertEqual((team["project_id"], team["project"]), (other.pk, "Renamed"))

    def test_allowance_is_isolated_by_client(self):
        token = self.token_for(self.member, "identity memberships")
        other = Application.objects.create(
            name="Other client",
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=CALLBACK,
        )
        OAuthClientScopeAllowance.objects.create(application=other, allow_memberships=True)
        AccessToken.objects.create(
            user=self.member,
            application=other,
            token="other-client-token",
            expires=timezone.now() + timedelta(minutes=5),
            scope="identity memberships",
        )
        OAuthClientScopeAllowance.objects.filter(application=self.application).update(allow_memberships=False)
        url = reverse("club_oauth:member")
        self.assertEqual(
            Client().get(url, {"scope": "memberships"}, **self.authorization_header(token)).status_code, 403
        )
        self.assertEqual(
            Client().get(url, {"scope": "memberships"}, HTTP_AUTHORIZATION="Bearer other-client-token").status_code,
            200,
        )

    def test_officer_status_matches_repo_role_semantics(self):
        cases = {
            self.officer: {"is_officer": True, "is_project_manager": False, "is_team_lead": False},
            self.pm: {"is_officer": False, "is_project_manager": True, "is_team_lead": False},
            self.lead: {"is_officer": False, "is_project_manager": False, "is_team_lead": True},
            self.member: {"is_officer": False, "is_project_manager": False, "is_team_lead": False},
        }
        for user, expected in cases.items():
            with self.subTest(user=user.username):
                self.client.force_login(user)
                code = self.issue_code(scope="identity officer_status")
                token = self.exchange(code).json()
                body = Client().get(reverse("club_oauth:member"), **self.authorization_header(token)).json()
                self.assertEqual(body["officer_status"], expected)

    def test_member_endpoint_reflects_live_assignments_without_flattening(self):
        code = self.issue_code(scope="identity officer_status memberships")
        token = self.exchange(code).json()
        auth = self.authorization_header(token)

        body = Client().get(reverse("club_oauth:member"), **auth).json()
        self.assertEqual(
            body["memberships"],
            [
                {
                    "type": "team",
                    "id": self.team.pk,
                    "name": "Test Team",
                    "role": "member",
                    "project": "Test Project",
                    "project_id": self.project.pk,
                }
            ],
        )

        # Assignments changed after the token was issued: the lookup is live,
        # and roles stay per-project/per-team rather than global.
        self.team.leads.add(self.member)
        new_project = Project.objects.create(name="New Project")
        new_project.managers.add(self.member)

        body = Client().get(reverse("club_oauth:member"), **auth).json()
        roles = {(m["type"], m["id"], m["role"]) for m in body["memberships"]}
        self.assertIn(("team", self.team.pk, "lead"), roles)
        self.assertIn(("project", new_project.pk, "manager"), roles)
        self.assertEqual(
            body["officer_status"],
            {"is_officer": False, "is_project_manager": True, "is_team_lead": True},
        )

    def test_denied_consent_issues_no_token_for_optional_scopes(self):
        response = self.client.post(
            self.authorization_url(scope="identity officer_status memberships"), {"decision": "deny"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(response["Location"]).query)["error"], ["access_denied"])
        self.assertFalse(Grant.objects.exists())
        self.assertFalse(AccessToken.objects.exists())

    def test_member_endpoint_requires_a_valid_token(self):
        response = Client().get(reverse("club_oauth:member"))
        self.assertEqual(response.status_code, 401)
        response = Client().get(reverse("club_oauth:member"), HTTP_AUTHORIZATION="Bearer not-a-real-token")
        self.assertEqual(response.status_code, 401)
