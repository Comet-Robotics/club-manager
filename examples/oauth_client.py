"""Local-only external web app demonstrating Club Manager Auth."""

import base64
import hashlib
import json
import os
import secrets
from dataclasses import dataclass, field
from getpass import getpass
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote_plus, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


HOST = "127.0.0.1"
PORT = 8001
CALLBACK = f"http://{HOST}:{PORT}/callback"
COOKIE = "club_oauth_demo"
SESSION_SECONDS = 600


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Send the client secret and bearer token only to the configured provider.
        return None


@dataclass
class Session:
    expires_at: float
    state: str | None
    verifier: str | None
    scopes: list[str] = field(default_factory=list)
    outcome: str = ""
    subject: str = ""
    member_data: dict | None = None
    unavailable_scopes: list[str] = field(default_factory=list)


def provider_json(url, *, data=None, authorization):
    request = Request(url, data=data, headers={"Authorization": authorization, "Accept": "application/json"})
    with build_opener(NoRedirects()).open(request, timeout=5) as response:
        return json.load(response)


class DemoHandler(BaseHTTPRequestHandler):
    issuer: str
    client_id: str
    client_secret: str
    scopes: list[str]
    sessions: dict[str, Session] = {}

    def log_message(self, format, *args):
        # BaseHTTPRequestHandler logs the full callback URL, which contains a code.
        pass

    def reply(self, *, html=None, location=None, cookie=None):
        self.send_response(303 if location else 200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        if cookie:
            self.send_header(
                "Set-Cookie", f"{COOKIE}={cookie}; HttpOnly; SameSite=Lax; Path=/; Max-Age={SESSION_SECONDS}"
            )
        if location:
            self.send_header("Location", location)
        if html is not None:
            self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        if html is not None:
            self.wfile.write(html.encode())

    def start(self, previous_session_id):
        self.sessions.pop(previous_session_id, None)
        session_id = secrets.token_urlsafe(32)
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.sessions[session_id] = Session(monotonic() + SESSION_SECONDS, state, verifier)
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": CALLBACK,
            "scope": " ".join(self.scopes),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        self.reply(location=f"{self.issuer}/oauth/authorize/?{urlencode(params)}", cookie=session_id)

    def complete_callback(self, query, session):
        if session is None or session.state is None or session.verifier is None:
            self.reply(location="/")
            return

        state, verifier = session.state, session.verifier
        # Consume this attempt before contacting the provider. A repeat callback
        # can't restart the exchange or replace the finished app session.
        session.state = session.verifier = None
        if query.get("iss") != [self.issuer] or query.get("state") != [state]:
            session.outcome = "invalid"
        elif query.get("error") == ["access_denied"]:
            session.outcome = "denied"
        elif len(query.get("code", [])) != 1 or "error" in query:
            session.outcome = "invalid"
        else:
            try:
                self.connect_account(query["code"][0], verifier, session)
            except (OSError, ValueError, KeyError, TypeError):
                session.outcome = "failed"
        self.reply(location="/")

    def connect_account(self, code, verifier, session):
        basic = base64.b64encode(f"{quote_plus(self.client_id)}:{quote_plus(self.client_secret)}".encode()).decode()
        token = provider_json(
            f"{self.issuer}/oauth/token/",
            authorization=f"Basic {basic}",
            data=urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": CALLBACK,
                    "code_verifier": verifier,
                }
            ).encode(),
        )
        if token["token_type"].lower() != "bearer" or set(token["scope"].split()) != set(self.scopes):
            raise ValueError("Unexpected access token response")
        identity = provider_json(f"{self.issuer}/oauth/identity/", authorization=f"Bearer {token['access_token']}")
        if not isinstance(identity["sub"], str) or not identity["sub"]:
            raise ValueError("Missing account ID")
        session.scopes = list(self.scopes)
        session.subject = identity["sub"]
        session.member_data = {}
        for scope in (scope for scope in self.scopes if scope in {"officer_status", "memberships"}):
            try:
                data = provider_json(
                    f"{self.issuer}/oauth/member/?{urlencode({'scope': scope})}",
                    authorization=f"Bearer {token['access_token']}",
                )
                session.member_data[scope] = data[scope]
            except HTTPError as exc:
                if exc.code != 403:
                    raise
                session.unavailable_scopes.append(scope)
        session.outcome = "connected"

    def home(self, session):
        title, detail = {
            "connected": ("Club Manager account connected", "The app received the account data you consented to."),
            "denied": ("Connection canceled", "Club Manager did not share your account ID."),
            "failed": ("Connection failed", "The app could not complete the exchange. Try connecting again."),
            "invalid": ("Connection could not be verified", "Start a new connection from this page."),
        }.get(
            session.outcome if session else "",
            ("Connect your club account", "Use Club Manager Auth to identify yourself in this separate web app."),
        )
        subject = (
            f"<dl><dt>Club Manager account ID</dt><dd>{escape(session.subject)}</dd></dl>"
            if session and session.subject
            else ""
        )
        membership_block = ""
        if session and session.member_data:
            data = session.member_data
            parts = []
            status = data.get("officer_status")
            if status:
                roles = [
                    label
                    for key, label in (
                        ("is_officer", "officer"),
                        ("is_project_manager", "project manager"),
                        ("is_team_lead", "team lead"),
                    )
                    if status.get(key)
                ]
                parts.append("<strong>Officer status:</strong> " + (", ".join(roles) or "none"))
            memberships = data.get("memberships")
            if memberships:
                items = "".join(
                    f"<li>{escape(m['name'])} — {escape(m['role'])}"
                    + (
                        f" ({escape(m['project'])}, project ID {escape(str(m['project_id']))})"
                        if m.get("project")
                        else ""
                    )
                    + "</li>"
                    for m in memberships
                )
                parts.append("<strong>Memberships:</strong><ul>" + items + "</ul>")
            membership_block = "<p>" + " ".join(parts) + "</p>"
        if session and session.unavailable_scopes:
            membership_block += "<p>Unavailable scopes: " + escape(", ".join(session.unavailable_scopes)) + "</p>"
        button = "Connect again" if session and session.outcome else "Continue with Club Manager"
        self.reply(
            html=f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title} | External OAuth demo</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; padding: 2rem 1rem; background: #f0f4f8; color: #142332;
      font: 1rem/1.5 system-ui, sans-serif; }}
    main {{ max-width: 32rem; margin: 8vh auto 0; padding: clamp(1.25rem, 5vw, 2.5rem);
      background: white; border: 1px solid #cbd5e1; border-radius: 1rem; }}
    h1 {{ font-size: clamp(1.5rem, 5vw, 2rem); line-height: 1.2; }}
    .label {{ color: #155e75; font-size: .8rem; font-weight: 700; letter-spacing: .09em;
      text-transform: uppercase; }}
    dl {{ padding: .85rem 1rem; background: #f0f4f8; border-radius: .5rem; }}
    dt {{ font-size: .875rem; }}
    dd {{ margin: 0; font: 700 1.25rem monospace; overflow-wrap: anywhere; }}
    a {{ display: inline-block; margin-top: .85rem; padding: .65rem 1rem; background: #155e75;
      color: white; border-radius: .5rem; font-weight: 600; text-decoration: none; }}
  </style>
</head>
<body><main>
  <p class="label">External OAuth demo</p>
  <h1>{title}</h1>
  <p>{detail}</p>
  {subject}
  {membership_block}
  <a href="/start">{button}</a>
</main></body>
</html>"""
        )

    def do_GET(self):
        if self.headers.get("Host") != f"{HOST}:{PORT}":
            self.send_error(400)
            return
        for session_id, session in list(self.sessions.items()):
            if session.expires_at <= monotonic():
                del self.sessions[session_id]
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            cookies = SimpleCookie()
        cookie = cookies.get(COOKIE)
        session_id = cookie.value if cookie else ""
        parts = urlsplit(self.path)
        if parts.path == "/start":
            self.start(session_id)
        elif parts.path == "/callback":
            self.complete_callback(parse_qs(parts.query), self.sessions.get(session_id))
        elif parts.path == "/":
            self.home(self.sessions.get(session_id))
        else:
            self.send_error(404)


def main():
    DemoHandler.issuer = os.environ.get("CLUB_OAUTH_ISSUER", "http://localhost:8000").rstrip("/")
    DemoHandler.scopes = [scope for scope in (os.environ.get("CLUB_OAUTH_SCOPES") or "identity").split() if scope]
    if not DemoHandler.scopes:
        raise SystemExit("Provide at least one OAuth scope via CLUB_OAUTH_SCOPES.")
    DemoHandler.client_id = os.environ.get("CLUB_OAUTH_CLIENT_ID") or input("Client ID: ").strip()
    DemoHandler.client_secret = os.environ.get("CLUB_OAUTH_CLIENT_SECRET") or getpass("Client secret: ")
    if not DemoHandler.client_id or not DemoHandler.client_secret:
        raise SystemExit("Provide the client ID and secret from your local registration.")
    with HTTPServer((HOST, PORT), DemoHandler) as server:
        print(f"External OAuth demo: http://{HOST}:{PORT}/")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
