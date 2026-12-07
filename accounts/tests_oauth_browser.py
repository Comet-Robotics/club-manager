"""Opt-in Chromium regression for the cross-site OAuth consent form with optional scopes."""

import os
import secrets
import subprocess
from http.server import ThreadingHTTPServer
from threading import Thread
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import LiveServerTestCase, modify_settings, override_settings
from oauth2_provider.models import Application, AccessToken, Grant
from oauth2_provider.settings import oauth2_settings

from accounts.models import OAuthClientScopeAllowance
from examples import oauth_client
from projects.models import Project, Team


@skipUnless(os.environ.get("RUN_OAUTH_BROWSER_TEST") == "1", "Requires agent-browser and Chromium")
@modify_settings(MIDDLEWARE={"remove": "debug_toolbar.middleware.DebugToolbarMiddleware"})
@override_settings(
    DEBUG=True,
    FEATURE_FLAGS={"OAUTH_PROVIDER": True},
    SESSION_COOKIE_SAMESITE="Lax",
)
class OAuthBrowserTests(LiveServerTestCase):
    host = "localhost"

    def test_member_can_approve_and_cancel_on_another_site(self):
        password = secrets.token_urlsafe(24)
        reviewer = User.objects.create_user("browser-reviewer", password=password)
        self.addCleanup(self.browser, "close", check=False)
        server = ThreadingHTTPServer(("127.0.0.1", 0), oauth_client.DemoHandler)
        self.addCleanup(server.server_close)
        port = server.server_port
        origin = f"http://127.0.0.1:{port}"
        callback = f"{origin}/callback"
        secret = secrets.token_urlsafe(32)
        application = Application.objects.create(
            name="Browser Demo",
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=callback,
            client_secret=secret,
        )
        OAuthClientScopeAllowance.objects.create(
            application=application,
            allow_officer_status=True,
            allow_memberships=True,
        )
        project = Project.objects.create(name="Browser Project")
        team = Team.objects.create(name="Browser Team", project=project)
        team.members.add(reviewer)
        provider_settings = dict(oauth2_settings.user_settings, OIDC_ISS_ENDPOINT=self.live_server_url)
        scopes = ["identity", "officer_status", "memberships"]
        with (
            self.settings(OAUTH2_PROVIDER=provider_settings),
            patch.object(oauth_client.DemoHandler, "scopes", scopes, create=True),
            patch.multiple(oauth_client, PORT=port, CALLBACK=callback),
            patch.multiple(
                oauth_client.DemoHandler,
                issuer=self.live_server_url,
                client_id=application.client_id,
                client_secret=secret,
                sessions={},
                create=True,
            ),
        ):
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                self.browser("open", origin)
                self.browser("click", "a[href='/start']")
                self.browser("wait", "#id_username")
                self.browser("fill", "#id_username", "browser-reviewer")
                self.browser("fill", "#id_password", password)
                self.browser("click", "form button[type=submit]")
                # The consent page lists each requested scope before approval.
                self.browser("wait", "button[value='allow']")
                self.browser("click", "button[value='allow']")
                self.assert_outcome(
                    origin,
                    "Club Manager account connected",
                    expected_text=("Browser Team", "member"),
                )
                # The one-time code is consumed and one access token is minted.
                self.assertEqual(Grant.objects.count(), 0)
                self.assertEqual(AccessToken.objects.count(), 1)

                # Role and membership changes are looked up live at the resource endpoint.
                self.browser("click", "a[href='/start']")
                self.browser("wait", "button[value='allow']")
                team.leads.add(reviewer)
                project.managers.add(reviewer)
                self.browser("click", "button[value='allow']")
                self.assert_outcome(origin, "Club Manager account connected", expected_text=("Browser Team", "lead"))
                # A fresh consent creates a new code and a new token; the first is still valid.
                self.assertEqual(Grant.objects.count(), 0)
                self.assertEqual(AccessToken.objects.count(), 2)

                self.browser("click", "a[href='/start']")
                self.browser("wait", "button[value='deny']")
                self.browser("click", "button[value='deny']")
                self.assert_outcome(origin, "Connection canceled")
                # Cancellation skips issuance; both previously minted tokens remain valid.
                self.assertEqual(AccessToken.objects.count(), 2)
            finally:
                server.shutdown()
                thread.join()

    def assert_outcome(self, origin, heading, expected_text=()):
        self.browser("wait", "--fn", "document.querySelector('h1') && !document.querySelector('button[value=allow]')")
        contents = self.browser("get", "text", "body")
        self.assertFalse("CSRF verification failed" in contents, "Chromium's consent POST was rejected by CSRF")
        self.assertTrue(heading in contents, f"Expected {heading!r} in the demo")
        self.assertTrue(self.browser("get", "url").strip() == f"{origin}/", "Expected a clean demo home URL")
        for fragment in expected_text:
            self.assertIn(fragment, contents, f"Expected {fragment!r} in the demo page")

    def browser(self, *args, check=True):
        if not hasattr(self, "browser_session"):
            self.browser_session = f"club-oauth-test-{secrets.token_hex(8)}"
        result = subprocess.run(
            ["agent-browser", "--session", self.browser_session, *args],
            capture_output=True,
            text=True,
            timeout=35,
        )
        if check and result.returncode:
            self.fail(f"Browser command failed: {' '.join(args[:2])}")
        return result.stdout
