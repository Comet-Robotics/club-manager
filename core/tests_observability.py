from unittest import mock

import sentry_sdk
from django.test import RequestFactory, SimpleTestCase, TestCase
from sentry_sdk.integrations.wsgi import SentryWsgiMiddleware
from sentry_sdk.transport import Transport

from clubManager import observability, settings
from clubManager.observability import init_sentry, resolve_tenant
from clubManager.utils import parse_bool


class ParseBoolTests(TestCase):
    def test_accepts_truthy_and_falsy_values_with_surrounding_whitespace(self):
        for value in ("y", "yes", "t", "true", "on", "1"):
            with self.subTest(value=value):
                self.assertTrue(parse_bool(f"  {value.upper()}  "))

        for value in ("n", "no", "f", "false", "off", "0"):
            with self.subTest(value=value):
                self.assertFalse(parse_bool(f"  {value.upper()}  "))

    def test_rejects_unknown_values(self):
        with self.assertRaises(ValueError):
            parse_bool("sometimes")


class InitSentryTests(TestCase):
    """
    The conditions under which Sentry must stay quiet.

    Reporting from a developer's laptop pollutes the issue feed for everyone sharing the
    project, and an instance has to be able to opt out, so each of these paths is worth
    pinning down.
    """

    def _init_sentry(
        self,
        *,
        debug: bool = False,
        public_url: str = "https://example.org",
        sentry_enabled: bool = True,
        dsn: str = "https://sentry.example/123",
        environment: str = "test",
        release: str | None = None,
        traces_sample_rate: float = 0.2,
        profile_session_sample_rate: float = 0.5,
        configured_tenant: str = "",
    ) -> bool:
        return init_sentry(
            debug=debug,
            public_url=public_url,
            sentry_enabled=sentry_enabled,
            dsn=dsn,
            environment=environment,
            release=release,
            traces_sample_rate=traces_sample_rate,
            profile_session_sample_rate=profile_session_sample_rate,
            configured_tenant=configured_tenant,
        )

    def test_disabled_in_debug(self):
        self.assertFalse(self._init_sentry(debug=True))

    def test_disabled_when_flag_is_falsy(self):
        self.assertFalse(self._init_sentry(sentry_enabled=False))

    def test_disabled_when_dsn_is_blank(self):
        self.assertFalse(self._init_sentry(dsn=""))

    def test_debug_wins_over_an_explicitly_enabled_flag(self):
        # Turning the flag on locally must not start reporting anyway.
        self.assertFalse(self._init_sentry(debug=True, sentry_enabled=True))

    def test_unparseable_flag_falls_back_to_enabled_in_settings(self):
        # A typo in the env var shouldn't silently switch reporting off.
        with mock.patch.dict("os.environ", {"SENTRY_ENABLED": "maybe"}):
            self.assertTrue(settings._env_value("SENTRY_ENABLED", True, parse_bool, "truth value"))

    def test_enabled_flag_uses_shared_truth_parser(self):
        with mock.patch.dict("os.environ", {"SENTRY_ENABLED": "  off  "}):
            self.assertFalse(settings._env_value("SENTRY_ENABLED", True, parse_bool, "truth value"))

    def test_sample_rate_uses_shared_env_parser(self):
        with mock.patch.dict("os.environ", {"SENTRY_TRACES_SAMPLE_RATE": " 0.35 "}):
            self.assertEqual(settings._env_value("SENTRY_TRACES_SAMPLE_RATE", 0.2, float, "number"), 0.35)

    def test_invalid_sample_rate_uses_default(self):
        with mock.patch.dict("os.environ", {"SENTRY_TRACES_SAMPLE_RATE": "not-a-number"}):
            self.assertEqual(settings._env_value("SENTRY_TRACES_SAMPLE_RATE", 0.2, float, "number"), 0.2)


class ResolveTenantTests(TestCase):
    """Instances share one Sentry project, so events must stay attributable."""

    def test_defaults_to_public_url_hostname(self):
        self.assertEqual(
            resolve_tenant("https://portal.cometrobotics.org/x", configured_tenant=""),
            "portal.cometrobotics.org",
        )

    def test_explicit_tenant_wins(self):
        self.assertEqual(
            resolve_tenant("https://portal.cometrobotics.org", configured_tenant="comet-robotics"),
            "comet-robotics",
        )

    def test_falls_back_when_public_url_is_missing(self):
        self.assertEqual(resolve_tenant(None, configured_tenant=""), "unknown")


class SpanAttributeTests(TestCase):
    """
    Spans need the tenant stamped on separately.

    In stream mode spans are their own envelope items and never pass through the event
    scope, so the global scope tags that cover errors and logs do not reach them. Without
    `before_send_span` the trace data arrives unattributable -- which is the whole point
    of the tenant.
    """

    def setUp(self):
        self._saved = dict(observability._SPAN_ATTRIBUTES)
        observability._SPAN_ATTRIBUTES.clear()
        observability._SPAN_ATTRIBUTES.update({"tenant": "some-club", "service": "web"})
        self.addCleanup(self._restore)

    def _restore(self):
        observability._SPAN_ATTRIBUTES.clear()
        observability._SPAN_ATTRIBUTES.update(self._saved)

    def test_attributes_are_added_to_a_span(self):
        span = observability._before_send_span({"name": "GET /"}, None)
        self.assertEqual(span["attributes"]["tenant"], "some-club")
        self.assertEqual(span["attributes"]["service"], "web")

    def test_existing_attributes_are_preserved(self):
        span = observability._before_send_span({"attributes": {"http.method": "GET"}}, None)
        self.assertEqual(span["attributes"]["http.method"], "GET")
        self.assertEqual(span["attributes"]["tenant"], "some-club")

    def test_set_service_retags_spans_not_just_events(self):
        # The bot corrects its service tag after settings.py initialized the SDK; spans
        # emitted afterwards have to pick that up too.
        with mock.patch("sentry_sdk.get_client") as get_client:
            get_client.return_value.is_active.return_value = True
            observability.set_service("discord-bot")

        span = observability._before_send_span({}, None)
        self.assertEqual(span["attributes"]["service"], "discord-bot")


class AuthenticationTelemetryTests(SimpleTestCase):
    def test_login_and_oauth_error_reports_drop_request_and_exception_values(self):
        for path in ("/accounts/login/", "/oauth/token/", "/admin/oauth2_provider/application/add/"):
            with self.subTest(path=path):
                url = f"https://club.example{path}"
                frame = {"function": "post", "vars": {"value": "marker"}}
                exception = {"type": "ValueError", "value": "marker", "stacktrace": {"frames": [frame]}}
                event = {
                    "request": {
                        "url": f"{url}?next=%2Foauth%2Fauthorize%2F%3Fstate%3Dmarker",
                        "method": "POST",
                        "headers": {"Authorization": "marker"},
                        "data": {"next": "/oauth/authorize/?state=marker"},
                        "query_string": "marker",
                        "cookies": {"sessionid": "marker"},
                    },
                    "exception": {"values": [exception]},
                    "breadcrumbs": {"values": [{"message": "marker"}]},
                    "extra": {"value": "marker"},
                    "logentry": {"message": "marker"},
                }
                self.assertEqual(observability._before_send(event, None)["request"], {"url": url, "method": "POST"})
                self.assertEqual(frame, {"function": "post"})
                self.assertNotIn("marker", str(event))

    def test_already_sampled_authentication_span_keeps_only_safe_attributes(self):
        with observability.sensitive_request_scope("/unrelated/", "https://club.example/accounts/login/?next=marker"):
            self.assertEqual(observability._trace_sample_rate({"parent_sampled": True}, 1.0), 0.0)
            span = observability._before_send_span(
                {
                    "name": "GET /accounts/login/?next=marker",
                    "attributes": {
                        "url.full": "https://club.example/accounts/login/?next=marker",
                        "http.query": "next=marker",
                        "http.request.header.referer": "marker",
                        "http.request.method": "GET",
                        "http.response.status_code": 302,
                    },
                },
                None,
            )
            self.assertEqual(span["name"], "Authentication request")
            self.assertEqual(span["attributes"]["http.response.status_code"], 302)
            self.assertNotIn("marker", str(span))
        self.assertEqual(observability._trace_sample_rate({}, 0.2), 0.2)

    def test_wsgi_sends_redacted_error_but_no_sensitive_logs_or_streamed_spans(self):
        from clubManager import wsgi

        class MemoryTransport(Transport):
            envelopes: list[bytes] = []

            def capture_envelope(self, envelope):
                self.envelopes.append(envelope.serialize())

        def application(environ, start_response):
            sentry_sdk.add_breadcrumb(message="breadcrumb-marker")
            sentry_sdk.logger.info("log-marker")
            sentry_sdk.capture_exception(ValueError("error-marker"))
            start_response("200 OK", [])
            return [b"OK"]

        with (
            mock.patch("sentry_sdk.init") as sdk_init,
            mock.patch("sentry_sdk.get_global_scope"),
            mock.patch.dict(observability._SPAN_ATTRIBUTES, clear=True),
        ):
            init_sentry(
                debug=False,
                public_url="https://club.example",
                sentry_enabled=True,
                dsn="https://public@sentry.example/123",
                environment="test",
                release=None,
                traces_sample_rate=1.0,
                profile_session_sample_rate=0,
                testing=False,
            )
            options = dict(sdk_init.call_args.kwargs, transport=MemoryTransport, default_integrations=False)

        responses = {}
        for path in ("/accounts/login/?next=%2Foauth%2Fauthorize%2F%3Fstate%3Dquery-marker", "/ordinary/"):
            MemoryTransport.envelopes.clear()
            with (
                sentry_sdk.isolation_scope() as scope,
                sentry_sdk.Client(**options) as client,
                mock.patch.object(wsgi, "django_application", SentryWsgiMiddleware(application)),
            ):
                scope.set_client(client)
                request = RequestFactory().post(
                    path, {"password": "form-marker"}, HTTP_AUTHORIZATION="Basic auth-marker"
                )
                response = wsgi.application(request.environ, lambda status, headers: None)
                self.assertEqual(list(response), [b"OK"])
                response.close()
                client.flush()
                responses[path.split("?")[0]] = b"".join(MemoryTransport.envelopes)

        login = responses["/accounts/login/"]
        self.assertIn(b"/accounts/login/", login)
        self.assertIn(b"ValueError", login)
        self.assertNotIn(b"marker", login)
        self.assertNotIn(b'"type":"span"', login)
        ordinary = responses["/ordinary/"]
        self.assertIn(b"breadcrumb-marker", ordinary)
        self.assertIn(b"log-marker", ordinary)
        self.assertIn(b'"type":"span"', ordinary)
