# Club Manager Auth

An external server-side web application can use a Club Manager account to sign a user in. Club Manager handles the password and consent. The app receives a stable account identifier from the instance the user signed into.

## Register a client

1. Set `FLAG_OAUTH_PROVIDER=true` and `PUBLIC_URL` to the canonical HTTPS origin of your Club Manager instance. Run the normal `manage.py migrate` step. The feature defaults off. The instance must enforce HTTPS at its public ingress.
2. In Django admin (`/admin/`), a **superuser** opens **Django OAuth Toolkit → Applications → Add**. Enter a user-facing name and the exact callback URI. Use HTTPS. For local development only, `DEBUG=1` allows HTTP callbacks on `127.0.0.1` with the port included.
3. Generate a secret with `python -c 'import secrets; print(secrets.token_urlsafe(32))'`. Save it in the external application's server-side secret store and enter it in admin. Club Manager hashes it, so it cannot be retrieved later. On the same form, under **Optional OAuth scope allowances**, tick the scopes the app needs: **officer status** (officer/project manager/team lead) and/or **memberships** (projects and teams). Leave both unticked for identity-only clients. Save the application and copy its generated client ID.

To rotate the secret, enter a new one on the application and update the external app. The old secret immediately stops working for code exchanges; already-issued access tokens expire after five minutes. To revoke the client and delete its codes and access tokens, delete the application in admin. Ordinary Django staff do not have access to this registration screen.

Existing applications keep working unchanged: without an allowance row they stay identity-only by default. A client can only receive scopes the user consented to *and* the admin allowed; requesting a disallowed scope fails at the consent step with `invalid_scope`.

Every protected member-data request checks the client's current allowances as well as the token's granted scopes. Disabling an allowance blocks that data on subsequent requests, without revoking the token; requests already in flight and data already cached by a client cannot be recalled. Re-enabling the allowance can restore access for an otherwise valid, previously consented token until it expires. It never grants a scope the user did not consent to. Deleting the allowance row disables both optional scopes; identity remains available.

The client type, consent behavior, and permissions are fixed by Club Manager. This integration supports confidential web clients only.

## Integration contract

All paths below are relative to the configured Club Manager origin (`PUBLIC_URL`, with no trailing slash).

1. **`GET /oauth/authorize/`** — send the browser here with `response_type=code`, `client_id`, the exact `redirect_uri`, `scope`, a random browser-session-bound `state`, and `code_challenge` / `code_challenge_method=S256` per [RFC 7636](https://www.rfc-editor.org/rfc/rfc7636). `scope` is `identity` alone, or `identity` plus any of `officer_status` and `memberships` that the admin allowed for this client. Store the verifier on your server. Use a fresh verifier and state for each attempt. Club Manager uses its existing login page if there is no session, then asks the user to allow or cancel, listing each requested scope with what it discloses.
2. **Callback** — verify `state` and the [RFC 9207](https://www.rfc-editor.org/rfc/rfc9207) `iss` (the configured Club Manager origin) before accepting a `code` or an `error`. Cancellation returns `error=access_denied`. An invalid client or unregistered callback stays on Club Manager. The code is single-use and expires after 60 seconds. Remove callback parameters from the browser URL after processing them.
3. **`POST /oauth/token/`** — authenticate using HTTP Basic with the client ID and secret (form-encode each before joining with `:` and Base64 encoding). In the `application/x-www-form-urlencoded` body send `grant_type=authorization_code`, `code`, the same `redirect_uri`, and `code_verifier`. The JSON response contains `access_token`, `token_type=Bearer`, `expires_in=300`, and `scope`, the space-separated granted scopes.
4. **`GET /oauth/identity/`** — send `Authorization: Bearer <access_token>` from the server. A successful response is `{"sub":"123"}`. Works with any granted scope. Treat `sub` as an opaque, stable string within one Club Manager issuer; use `(iss, sub)` as the local account key if you support more than one instance. Your app manages its own session.
5. **`GET /oauth/member/`** — send `Authorization: Bearer <access_token>` from the server. Without a query, returns `{"sub":"123"}` plus optional fields both granted to the token and currently allowed to its client: `officer_status` (`{"is_officer": ..., "is_project_manager": ..., "is_team_lead": ...}`) and/or `memberships` (a list of `{"type": "project"|"team", "id", "name", "role", ...}` entries). To require particular data, pass `scope=officer_status`, `scope=memberships`, or `scope=officer_status%20memberships`. The response contains only the selected fields plus `sub`; if any selected scope was not granted or is no longer allowed, the entire request returns `403` with `{"error":"insufficient_scope"}` and a Bearer challenge. An empty, repeated, or unknown `scope`, or an unknown query parameter, returns `400 invalid_request`. Identity-only clients can continue using `/oauth/identity/` or the unqualified member endpoint.

**Scopes:**

- `identity` — your Club Manager account ID. Required for every client.
- `officer_status` — whether you are an officer (superuser in repo semantics), a project manager of any project, or a team lead of any team. Admin allowance required.
- `memberships` — direct assignments only, looked up live. A project entry exists only when the user is in `Project.managers`, with role `manager`; a team entry exists only when the user is in `Team.leads` or `Team.members`, with role `lead` taking precedence if both apply. Each team includes its parent project's name in `project` and stable database ID in `project_id`. A team assignment does not imply a project entry, and project management does not imply team membership. Admin allowance required.

This is OAuth 2.0 with Club Manager resource endpoints, with no OIDC ID token, discovery, email, username, roles, or membership claims beyond the scopes above. There are no refresh tokens or self-service client registration. Keep client secrets, verifiers and access tokens server-side; avoid logging callback queries, authorization headers, and token request bodies.

Club Manager uses [Django OAuth Toolkit](https://django-oauth-toolkit.readthedocs.io/en/latest/) for OAuth protocol handling and persistence. To clean up expired token and grant records, run `manage.py cleartokens` as part of database maintenance.

## Run the local demo

Use an isolated local development database. Follow the [development setup](../README.md#development-environment-setup) to install dependencies and set up PostgreSQL. Set these values in your local `.env`:

```dotenv
FLAG_OAUTH_PROVIDER=true
DEBUG=1
PUBLIC_URL=http://localhost:8000
SENTRY_ENABLED=0
```

Use `localhost:8000` for Club Manager and `127.0.0.1:8001` for the demo so the browser treats them as separate sites. In the repo root:

```sh
pipenv run python manage.py migrate
pipenv run python manage.py setup_cache_table
# If your dev setup didn't create an operator, create a synthetic one:
pipenv run python manage.py createsuperuser --username oauth-operator --email operator@example.test
pipenv run python manage.py shell -c 'from django.contrib.auth.models import User; from getpass import getpass; User.objects.create_user("oauth-reviewer", password=getpass("Local reviewer password: "))'
pipenv run python manage.py runserver 127.0.0.1:8000
```

If `localhost` resolves only to IPv6 on your machine, bind the provider to `[::1]:8000` and keep using `http://localhost:8000` in the browser.

1. As the local superuser, register `External OAuth Demo` using the steps above. Enter exactly `http://127.0.0.1:8001/callback` as the redirect URI.
2. In a second terminal run `CLUB_OAUTH_SCOPES="identity officer_status memberships" pipenv run python examples/oauth_client.py`. Enter the client ID and secret at the private prompts. This example uses Python's standard library, runs in a separate process, and stores its demo sessions only in memory.
3. In a separate browser profile or private window, open `http://127.0.0.1:8001/` and select **Continue with Club Manager**. Use the `oauth-reviewer` member account at Club Manager, then pick **Allow access**. The consent page lists the requested scopes before you approve. The demo page should show **Club Manager account connected**, the synthetic account ID, and (for an officer/PM/lead test account) the officer status and memberships Club Manager consented to share.
4. Pick **Connect again**, then **Cancel** on the consent page. The demo should show **Connection canceled**. Since you're still signed into Club Manager, the second attempt should go straight to consent.

The demo requests each optional field explicitly and reports a 403 as unavailable. It caches the result in its short-lived in-memory demo session; it does not refresh data already displayed after an allowance changes. Real clients should choose an appropriate cache lifetime and handle access changes on later requests.

For screenshots or recording, show the demo landing page, the consent panel, and the final connected or canceled page. Capture the page content only; leave out the URL bar, browser network tools, terminal, credentials, and credential-entry screens.

### Chromium regression test

With the development database configured, install [agent-browser](https://agent-browser.dev/) and run `agent-browser install` or point `AGENT_BROWSER_EXECUTABLE_PATH` at an existing Chromium or Chrome binary. Set `PUBLIC_URL` explicitly: local HTTP is permitted only with `DEBUG=1`; with `DEBUG=0` the enabled provider requires an HTTPS origin. Run:

```sh
DEBUG=1 PUBLIC_URL=http://localhost:8000 FLAG_OAUTH_PROVIDER=true RUN_OAUTH_BROWSER_TEST=1 pipenv run python manage.py test accounts.tests_oauth_browser
DEBUG=0 PUBLIC_URL=https://club.example.test FLAG_OAUTH_PROVIDER=true RUN_OAUTH_BROWSER_TEST=1 pipenv run python manage.py test accounts.tests_oauth_browser
```

The HTTPS origin in the second command is a test-only settings value, not a deployed server. The test enables OAuth for its own loopback servers, creates a temporary client and user in Django’s test database, and runs without the Django Debug Toolbar. It drives unmodified Chromium through login, approval, and cancellation, then checks that the demo returns to a URL without OAuth parameters. It is opt-in because the standard Django CI job does not install a browser.

## Logging boundaries

The consent form uses a `same-origin` referrer policy so the browser can send a valid origin on the CSRF-protected POST. OAuth redirects and API responses use `no-referrer`. Django's login page uses `same-origin`; requests from that page can still carry its continuation URL in a same-origin Referer.

Club Manager's Sentry application entry points filter login, OAuth and OAuth admin requests, including same-origin requests that refer back to those pages. Error reports keep method, URL without query and exception type, but omit request headers/body/cookies, exception text and frame locals, and breadcrumbs. Authentication logs and trace sampling are suppressed in those request scopes. If a span was already sampled, its name and attributes are reduced to a fixed label and safe operational fields.

The repository's Gunicorn unit and nginx site template use path-only access logs without Referer. This does not rewrite historical logs or configure other proxies, Cloudflare, nginx error logs, Django's local development access logging, external applications, or independently installed telemetry. In particular, external apps must configure their callback access logs to omit the query before using this integration.
