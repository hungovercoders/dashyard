# Sign-in

Nobody reaches a dashboard, the admin UI or the API without signing in. dashyard does not
keep passwords: people sign in with your OpenID Connect provider (Okta, Entra ID,
Keycloak, Google, Cognito, ...), and what they may see is decided by the groups the
provider says they are in.

## Locally: the dev stub

With no provider configured, dashyard signs everyone in as one made-up person. This only
exists in local mode; dashyard refuses to start in AWS mode without a provider.

| Variable | Default | |
| --- | --- | --- |
| `DASHYARD_DEV_EMAIL` | `dev@localhost` | who everyone is |
| `DASHYARD_DEV_GROUPS` | `admins,analysts` | the groups they are in |

Run `DASHYARD_DEV_GROUPS=analysts task up` to see dashyard as someone who is not an
administrator.

## With a provider

Register dashyard with your provider as a web application:

- **Redirect URI:** `https://login.<apps domain>/auth/callback`
  (locally `http://login.localhost:8000/auth/callback`). One URI, however many dashboards.
- **Flow:** authorization code with PKCE. A public client (no secret) is enough.
- **Claims:** the ID token must carry the person's groups. Most providers need to be
  told to include them.

Then configure dashyard:

| Variable | Default | |
| --- | --- | --- |
| `DASHYARD_OIDC_ISSUER` | | The provider's issuer URL. Setting it turns the dev stub off. |
| `DASHYARD_OIDC_CLIENT_ID` | | The client you registered. |
| `DASHYARD_OIDC_CLIENT_SECRET` | | Only if your provider insists on one. In AWS it would sit in the task definition as plain text; prefer a public client. |
| `DASHYARD_OIDC_CA_BUNDLE` | | A CA certificate file to trust for a provider with a private certificate (an in-house Keycloak, the AWS Emulator). |
| `DASHYARD_OIDC_ENDPOINT_URL` | | Where to reach the provider when that is not the issuer's own address. Requests for the issuer's host go here, still naming that host. For the AWS Emulator standing in for Cognito, as `AWS_ENDPOINT_URL` is for the SDKs. |
| `DASHYARD_OIDC_COGNITO` | | `true` if the provider is a Cognito user pool whose issuer address does not say so; it names one sign-out parameter differently. The stack's own pool needs nothing. |
| `DASHYARD_OIDC_GROUPS_CLAIM` | `groups` | The ID token claim listing groups (a list, or one string). Cognito: `cognito:groups`. |
| `DASHYARD_OIDC_SCOPES` | `openid email profile` | Add what your provider needs to release groups. |
| `DASHYARD_ADMIN_GROUPS` | `admins` | Comma-separated. Members may use the admin UI and API. |
| `DASHYARD_SESSION_HOURS` | `1` | How long the provider's word about a person is taken for. See [how long a session lasts](#how-long-a-session-lasts). |
| `DASHYARD_SESSION_SECRET` | | Signs dashyard's tokens. Unset, one is generated and kept in dashyard's bucket. |

dashyard reads the provider's discovery document, accepts only ID tokens signed with the
provider's published keys (never a shared-secret algorithm), and checks issuer, audience,
expiry and nonce.

Being an administrator does not let you view dashboards, and the other way round. Each
is its own list of groups.

## A Cognito user pool of dashyard's own

If you have no provider to point dashyard at, the AWS stack can make one:

```sh
task deploy -- -c domain=... -c certificate_arn=... -c data_buckets=... -c cognito=true
```

in place of `oidc_issuer` and `oidc_client_id`. It creates:

- a **user pool** where people sign in with their email address. Nobody can sign
  themselves up; an administrator adds them. Passwords are at least 12 characters;
- a **public app client** (no secret) for the authorization code flow with PKCE, whose
  only callback is `https://login.<domain>/auth/callback`;
- a **hosted sign-in page** at `https://dashyard-<account id>.auth.<region>.amazoncognito.com`
  (`-c cognito_domain_prefix=...` to choose the prefix; it must be unique in the region);
- a **group** for each of `admin_groups` (default `admins`).

dashyard itself does not know it is Cognito. It is given the pool as its OpenID Connect
provider and told that groups are in the `cognito:groups` claim. A dashboard's
`access.groups` are Cognito group names.

Adding people, and getting a token for the API:

```sh
task cognito-user -- ann@example.com --groups analysts          # asks for a password
task cognito-user -- root@example.com --groups admins
export DASHYARD_TOKEN=$(task cognito-token -- root@example.com)  # for the API and `dashyard deploy`
```

`cognito-user` creates the person (and any group that does not exist yet) and sets a
permanent password, taken from `COGNITO_PASSWORD` or asked for, never from the command
line. `cognito-token` needs AWS credentials that may administer the pool: the client
allows that one way of getting a token without the sign-in page, and no way for a person
to send their password anywhere but Cognito's own page.

What this costs you: user management is now yours (who exists, who is in which group,
password resets, MFA if you want it, which you would switch on in the pool). If your
organisation has a directory, point dashyard at that instead.

Signing out of dashyard also sends the browser to the pool's sign-out address, so that
"sign in again" asks for the password rather than letting the person straight back in.

**How far this is proven.** `tests/test_emulator_stack.py` deploys the stack with
`cognito=true` into the AWS Emulator and then: checks the pool and client are configured
as above; creates people with the same script; and runs dashyard against the pool, where
an administrator's ID token is accepted, an analyst's is refused for the admin API, an
access token (not an ID token) and a tampered token are refused, and a browser without a
session is sent to the pool's sign-in address with the right client and callback. The
tokens are real ones, signed by the emulated pool and checked against its published keys.
**Not proven:** a person typing their password into Cognito's hosted page and coming
back, because the emulator does not serve that page. The round trip itself is covered by
the tests against the built-in fake provider; with real Cognito it is still to be seen.

## What happens when someone opens a dashboard

```
browser                sales.<domain>           login.<domain>            provider
   | GET /                  |                        |                        |
   |----------------------->| no session             |                        |
   |<-- 303, sets a "pending" cookie ---------------->|                        |
   | GET /login?app=sales&state=...                  |                        |
   |------------------------------------------------>| not signed in          |
   |<-- 303 ---------------------------------------------------------------->|
   |                      (signs in)                                         |
   |<-- 303 /auth/callback?code=... ------------------------------------------|
   |------------------------------------------------>| checks the token,      |
   |                                                 | checks groups against  |
   |                                                 | sales' access.groups   |
   |<-- 303 sales.<domain>/_dashyard/session?ticket=...                       |
   |----------------------->| ticket is for "sales" and for this browser      |
   |<-- 303 /, sets the session cookie               |                        |
   | GET /  --------------->| forwards to the container                       |
```

- The **sign-in host** remembers you (a cookie of its own), so opening a second
  dashboard does not involve the provider again. It still checks your groups against
  that dashboard and issues a separate ticket.
- The **ticket** lives one minute, names one dashboard, and only works in the browser
  that started the sign-in (it must match that browser's "pending" cookie).
- The **session cookie** belongs to one host. It has no `Domain` attribute, is
  `HttpOnly` and `SameSite=Lax`, and over HTTPS is `Secure` and named
  `__Host-dashyard`, a prefix that makes browsers refuse it from any other host.
- If you are not in one of the dashboard's groups you are told so on the sign-in host,
  and never sent back with a ticket.
- Groups are checked again on every request, against the dashboard's current
  `access.groups`. Changing them shuts out people who are already signed in.

## How long a session lasts

Everything dashyard issues for a person carries the moment the provider last said who they
are and which groups they are in, and nothing is accepted more than
`DASHYARD_SESSION_HOURS` (one hour by default) after that moment. A session opened late in
a sign-in's life ends with that sign-in, not an hour later.

So that people are not interrupted every hour: once a sign-in is past half its life, the
next page the person opens goes round by the provider for a fresh one. While they are
still signed in at the provider this is a few redirects they do not see, and they arrive
where they were going. It is also when dashyard learns that their groups changed.

What follows from that:

- **Taking someone out of a group at the provider** shuts them out within the session
  length, with nothing to do in dashyard: at the next page they open after the half-way
  point, or when the session ends, whichever comes first.
- **Requests a page makes by itself** (fetches, an open WebSocket) are not redirected;
  they keep working until the session ends, and an open WebSocket is not cut even then.
  A page left open and never reloaded for longer than the session length will start
  getting 401s and needs a reload.

**Signing out** (`/_dashyard/logout` on any host) ends the person's sessions on every
dashboard and the admin UI, not only where they clicked, and, if the provider publishes a
sign-out address, the provider's own session too.

**An administrator can sign someone out everywhere**, for a lost laptop:

```sh
curl -X POST https://admin.<domain>/api/people/sign-out \
  -H "Authorization: Bearer $DASHYARD_TOKEN" -H "Content-Type: application/json" \
  -d '{"email": "ann@example.com"}'
```

or from the bottom of the admin UI's front page. It takes effect within 30 seconds on
every dashyard process. It does not remove access: the person can sign in again if the
provider lets them. To remove access, take them out of the group at the provider.

## What keeps dashboards apart

Dashboards are other people's code, served under one domain. Browsers treat sibling
subdomains as the same "site", so `SameSite` cookies do nothing between them. dashyard
does not rely on it:

| Risk | What stops it |
| --- | --- |
| A request reaches a container without sign-in | The gateway forwards nothing without a valid session for that dashboard. An unauthenticated visit does not even start the container. |
| A session for one dashboard is used on another | Each session token names its dashboard; any other host rejects it. So does the admin host, and the sign-in host. |
| A container steals the viewer's session | The container never receives it: dashyard's cookies and any `Authorization` header are removed before forwarding, and the cookie is `HttpOnly`. |
| One dashboard's page calls another dashboard, or the admin API, with the viewer's cookies | Refused by `Origin` and `Sec-Fetch-Site`, for every host: state-changing requests, cross-origin reads, WebSockets and framing. Only a top-level navigation (a link) may cross origins. |
| A container plants a cookie on its neighbours | `Set-Cookie` with a `Domain` other than the dashboard's own host is dropped, as are cookies named like dashyard's. Over HTTPS the `__Host-` prefix also stops scripts doing it. |
| A dashboard is registered as `login` or `admin` | Reserved names: `login`, `auth`, `admin`, `www`, `api`. |
| Someone forges the "who is looking" header | Anything starting `X-Dashyard-` from the browser is removed; dashyard's own is signed. |

Each of these has a test in `tests/test_security.py`.

Known limits: over plain HTTP (local development) there is no `__Host-` prefix, so a
script on one dashboard could plant a cookie for the parent domain; use HTTPS for
anything real. And dashyard does not rewrite the pages a container serves, so a
dashboard can still link or redirect you anywhere.

## What is recorded

dashyard keeps an audit log in its own bucket, one small object per event under
`audit/<dashboard>/`:

| Event | Recorded when |
| --- | --- |
| `session.opened` | someone is let in to a dashboard (once per session, not per request) |
| `sign-in.refused` | someone signed in but is in none of the dashboard's groups |
| `dashboard.registered`, `dashboard.changed`, `dashboard.removed` | by an administrator or a deploying repository |
| `deploy.refused` | a GitHub repository tried to deploy a dashboard it is not allowed to |
| `container.started`, `container.stopped`, `container.failed-to-start` | with who or what caused it: a visit, an administrator, the idle timeout, a failure |
| `deployers.changed` | the Deployers list was saved (under `audit/_system/`) |
| `sessions.ended` | someone signed out, or an administrator signed them out everywhere (under `audit/_system/`) |

Each record says when, who (an email address, or `owner/repo at ref`) and which
dashboard. Records never hold tokens, cookies or `env` values. A dashboard's recent
events are on its admin page and at `GET /api/dashboards/<name>/audit`; they outlive the
dashboard. In AWS they are kept for a year.

Records are written in the background, so a failure to write one never fails the request
that caused it; it is logged instead.

## Usage

From the same events dashyard keeps a small summary per dashboard, shown in the admin
UI's list and on each dashboard's page, and at `GET /api/dashboards/<name>/usage`: when it
was last opened, how many distinct people opened it and how many sessions there were in
the last 30 days, and how long its container ran, by day.

- It is counted when a session opens and when a container starts or stops, never per
  request. Running time is accurate to within dashyard's 15-second sweep, and survives a
  restart of dashyard.
- People are counted, not listed: the summary holds a short digest per viewer, not their
  address. Who opened what, by name, is in the audit log.
- Running time is also given in vCPU-hours and GB-hours, which is what Fargate bills by.
  Set `DASHYARD_VCPU_HOUR_PRICE` and `DASHYARD_GB_HOUR_PRICE` to your region's prices to
  see an estimated cost; dashyard does not guess them. The estimate covers the
  dashboard's container only, at its current size.

## Telling the container who is looking

Every forwarded request carries `X-Dashyard-Viewer`: a JWT signed by dashyard (ES256)
that expires after five minutes.

```json
{"iss": "dashyard", "aud": "sales", "sub": "...", "email": "ann@example.com",
 "groups": ["analysts", "emea"], "iat": 1767225600, "exp": 1767225900}
```

The container gets the public key to check it with in `DASHYARD_VIEWER_PUBLIC_KEY` (PEM),
and its own name, the expected audience, in `DASHYARD_NAME`. It holds nothing it could
sign one with. Using the header is optional.

```python
import os, jwt  # PyJWT with the "crypto" extra

viewer = jwt.decode(
    request.headers["X-Dashyard-Viewer"],
    os.environ["DASHYARD_VIEWER_PUBLIC_KEY"],
    algorithms=["ES256"],
    audience=os.environ["DASHYARD_NAME"],
    issuer="dashyard",
)
```

For a WebSocket the header is on the handshake only, so frameworks that keep one
connection open (Streamlit does) should check it once when the session starts and
remember the answer. `examples/sales/app.py` does exactly that.

## API callers

The JSON API on `admin.<domain>` takes `Authorization: Bearer <token>`:

- an ID token from your provider, for someone in the admin groups;
- locally, a dev token from `POST /dev/token`;
- from GitHub Actions, the workflow's own GitHub token, which can deploy the dashboards
  its repository (by name and by GitHub's permanent id) is listed for and do nothing else. See
  [deploying from GitHub Actions](deploy-aws.md#deploying-dashboards-from-github-actions).

A token is never a way in to a dashboard itself.
