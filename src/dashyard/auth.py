"""Who is looking at a dashboard, and the tokens that carry the answer around.

People sign in once, on the sign-in host, with an OpenID Connect provider (authorization
code flow with PKCE; dashyard never sees a password). Locally, with no provider
configured, a stub signs everyone in as one made-up person.

Everything after that is a token dashyard signs itself. Each kind has its own audience, so
one can never stand in for another:

  sso      cookie on the sign-in host: "this browser has signed in as ..."
  ticket   in a redirect, valid for a minute: "let this browser into dashboard X"
  session  cookie on one dashboard's host: "this browser may view dashboard X"
  viewer   header on each forwarded request: tells the container who is looking

The first three are HS256 with dashyard's secret. The viewer header is ES256, so a
container can check it with a public key and holds nothing it could sign one with.
"""

import base64
import hashlib
import hmac
import secrets
import ssl
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .config import Settings

# Providers sign ID tokens with a private key. Shared-secret algorithms are never accepted
# for them, so a token signed with something an attacker knows cannot pass as one.
PROVIDER_ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "PS256"]
VIEWER_HEADER = "x-dashyard-viewer"
VIEWER_SECONDS = 300
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class Viewer:
    sub: str
    email: str
    groups: tuple[str, ...]
    # When the sign-in provider last said who this is and which groups they are in. Every
    # token dashyard issues for them carries it, and none outlives it by more than the
    # session length: what a person may see is never older than that.
    since: float = field(default_factory=time.time)

    def may_view(self, groups: list[str]) -> bool:
        return bool(set(self.groups) & set(groups))

    @property
    def key(self) -> str:
        """What identifies this person across sessions: their email, or failing that their
        subject id at the provider."""
        return (self.email or self.sub).strip().lower()


def _viewer(claims: dict) -> Viewer:
    return Viewer(
        str(claims.get("sub", "")),
        str(claims.get("email", "")),
        tuple(claims["groups"]),
        float(claims.get("since", claims.get("iat", 0))),
    )


def reach(url: str, issuer: str, endpoint: str) -> tuple[str, dict[str, str]]:
    """Where to send a request meant for ``url``, and the headers to send with it.

    Normally just ``url``. With an ``endpoint`` (the provider is reached somewhere other
    than its issuer's address), a URL on the issuer's host goes to the endpoint instead and
    names the issuer's host in its Host header, the way an AWS SDK does with an endpoint
    override."""
    wanted = urlsplit(url)
    if not endpoint or wanted.netloc != urlsplit(issuer).netloc:
        return url, {}
    query = f"?{wanted.query}" if wanted.query else ""
    return f"{endpoint.rstrip('/')}{wanted.path}{query}", {"Host": wanted.netloc}


def discover(issuer: str, ca_bundle: str = "", endpoint: str = "") -> dict:
    """An OpenID Connect issuer's published configuration (OIDC discovery), with its keys.

    ``ca_bundle`` is a CA file to trust for an issuer with a private certificate;
    ``endpoint`` is where to reach it, if not at its own address (see ``reach``)."""
    url, headers = reach(f"{issuer}/.well-known/openid-configuration", issuer, endpoint)
    trust = ssl.create_default_context(cafile=ca_bundle) if ca_bundle else None
    try:
        response = httpx.get(
            url, headers=headers, timeout=10, **({"verify": trust} if trust else {})
        )
        response.raise_for_status()
        config = response.json()
    except (httpx.HTTPError, ValueError) as e:
        raise AuthError(f"could not read the configuration published at {issuer}: {e}") from e
    if config.get("issuer", "").rstrip("/") != issuer:
        raise AuthError(f"the provider at {issuer} says its issuer is {config.get('issuer')!r}")
    if not config.get("jwks_uri"):
        raise AuthError(f"the configuration published at {issuer} has no jwks_uri")
    keys_url, keys_headers = reach(config["jwks_uri"], issuer, endpoint)
    config["jwks_client"] = jwt.PyJWKClient(keys_url, headers=keys_headers, ssl_context=trust)
    config["trust"] = trust
    return config


class Auth:
    def __init__(self, settings: Settings, secret: str):
        self.settings = settings
        self.kind = "oidc" if settings.oidc_issuer else "dev"
        self.issuer = settings.oidc_issuer.rstrip("/")
        self.client_id = settings.oidc_client_id
        self._secret = secret
        self._provider: dict | None = None
        self._github: dict | None = None
        # The key for the viewer header is derived from the secret, so it stays the same
        # for as long as the secret does and containers started earlier can still check
        # headers after dashyard restarts.
        seed = hmac.new(secret.encode(), b"dashyard viewer header", hashlib.sha256).digest()
        number = int.from_bytes(seed, "big") % (_P256_ORDER - 1) + 1
        self._viewer_key = ec.derive_private_key(number, ec.SECP256R1())
        self.viewer_public_key = (
            self._viewer_key.public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        )

    # --- dashyard's own tokens ----------------------------------------------------------

    def _sign(self, audience: str, expires: float, viewer: Viewer, **claims) -> str:
        payload = {
            "aud": audience,
            "iat": int(time.time()),
            "exp": int(expires),
            "sub": viewer.sub,
            "email": viewer.email,
            "groups": list(viewer.groups),
            "since": viewer.since,
            **claims,
        }
        return jwt.encode(payload, self._secret, algorithm="HS256")

    def _verify(self, token: str, audience: str) -> dict:
        try:
            return jwt.decode(
                token or "", self._secret, algorithms=["HS256"], audience=audience,
                options={"require": ["exp", "aud"]},
            )  # fmt: skip
        except jwt.PyJWTError as e:
            raise AuthError(f"invalid token: {e}") from e

    @property
    def session_seconds(self) -> int:
        """How long the provider's word about a person is taken for."""
        return int(self.settings.session_hours * 3600)

    def expires(self, viewer: Viewer) -> float:
        """When everything issued for this sign-in stops being accepted."""
        return viewer.since + self.session_seconds

    def stale(self, viewer: Viewer) -> bool:
        """True once a sign-in is past half its life: time to ask the provider again, while
        that can still be done without the person noticing."""
        return time.time() - viewer.since > self.session_seconds / 2

    def sso(self, viewer: Viewer) -> str:
        return self._sign("dashyard-sso", self.expires(viewer), viewer)

    def viewer_from_sso(self, token: str) -> Viewer:
        return _viewer(self._verify(token, "dashyard-sso"))

    def ticket(self, viewer: Viewer, app: str, state: str) -> str:
        """Lets one browser (the one holding ``state``) open a session on one dashboard."""
        return self._sign(f"dashyard-ticket:{app}", time.time() + 60, viewer, state=state)

    def redeem(self, ticket: str, app: str, state: str | None) -> Viewer:
        claims = self._verify(ticket, f"dashyard-ticket:{app}")
        if not state or not secrets.compare_digest(state, str(claims.get("state", ""))):
            raise AuthError("this sign-in was started in another browser, or has been used")
        return _viewer(claims)

    def session(self, viewer: Viewer, app: str) -> str:
        return self._sign(f"dashyard-session:{app}", self.expires(viewer), viewer)

    def viewer_from_session(self, token: str, app: str) -> Viewer:
        """Only a session issued for this very dashboard verifies."""
        return _viewer(self._verify(token, f"dashyard-session:{app}"))

    def viewer_header(self, viewer: Viewer, app: str) -> str:
        """What the container is told about who is looking (see docs/sign-in.md)."""
        now = int(time.time())
        claims = {
            "iss": "dashyard",
            "aud": app,
            "iat": now,
            "exp": now + VIEWER_SECONDS,
            "sub": viewer.sub,
            "email": viewer.email,
            "groups": list(viewer.groups),
        }
        return jwt.encode(claims, self._viewer_key, algorithm="ES256")

    # --- API callers --------------------------------------------------------------------

    def viewer_from_bearer(self, token: str) -> Viewer:
        """An API caller's token: an ID token from the provider, or locally a dev token."""
        try:
            if self.kind == "dev":
                return _viewer(self._verify(token, "dashyard-dev"))
            return self._identity(self._provider_claims(token))
        except jwt.PyJWTError as e:
            raise AuthError(f"invalid token: {e}") from e

    def github_claims(self, token: str, audience: str) -> dict | None:
        """The claims of a GitHub Actions token (which repository and ref is running), or
        None if the token is not one. GitHub signs these itself; nothing is stored here."""
        issuer = self.settings.github_issuer.rstrip("/")
        try:
            if jwt.decode(token, options={"verify_signature": False}).get("iss") != issuer:
                return None
        except jwt.PyJWTError:
            return None
        try:
            if self._github is None:
                self._github = discover(issuer)
            return jwt.decode(
                token,
                self._github["jwks_client"].get_signing_key_from_jwt(token).key,
                algorithms=["RS256"],
                issuer=issuer,
                audience=audience,
                options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.PyJWTError as e:
            raise AuthError(f"invalid GitHub token: {e}") from e

    def dev_viewer(self) -> Viewer:
        """The local stub. Only exists when no provider is configured."""
        if self.kind != "dev":
            raise AuthError("the dev sign-in is disabled when a sign-in provider is configured")
        groups = tuple(g.strip() for g in self.settings.dev_groups.split(",") if g.strip())
        return Viewer("dev-user", self.settings.dev_email, groups)

    def dev_token(self) -> str:
        return self._sign("dashyard-dev", time.time() + 12 * 3600, self.dev_viewer())

    # --- OpenID Connect -----------------------------------------------------------------

    def _identity(self, claims: dict) -> Viewer:
        """Who an ID token says someone is. Groups come from the configured claim, which
        providers send as a list (or, a few, as one string)."""
        groups = claims.get(self.settings.oidc_groups_claim, [])
        if isinstance(groups, str):
            groups = groups.replace(",", " ").split()
        if not isinstance(groups, list):
            groups = []
        return Viewer(
            str(claims.get("sub", "")),
            str(claims.get("email", "")),
            tuple(str(g) for g in groups),
            # Now, by dashyard's own clock: the token has just been checked. Not the
            # provider's "iat", which is in whole seconds and may run behind, so that
            # signing in a moment after signing out would look like it came before.
            time.time(),
        )

    def _provider_claims(self, token: str, nonce: str | None = None) -> dict:
        """Verify an ID token issued by the provider for this client."""
        provider = self.provider()
        algorithms = [
            a
            for a in provider.get("id_token_signing_alg_values_supported", ["RS256"])
            if a in PROVIDER_ALGORITHMS
        ] or ["RS256"]
        claims = jwt.decode(
            token,
            provider["jwks_client"].get_signing_key_from_jwt(token).key,
            algorithms=algorithms,
            issuer=self.issuer,
            audience=self.client_id,
            options={"require": ["exp", "iss", "aud"]},
        )
        if claims.get("token_use", "id") != "id":  # Cognito also issues access tokens
            raise AuthError("not an ID token")
        if nonce is not None and claims.get("nonce") != nonce:
            raise AuthError("the sign-in response does not belong to this sign-in attempt")
        return claims

    def provider(self) -> dict:
        """The provider's published configuration, fetched once."""
        if self._provider is None:
            self._provider = discover(
                self.issuer, self.settings.oidc_ca_bundle, self.settings.oidc_endpoint_url
            )
        return self._provider

    def _endpoint(self, name: str) -> str:
        endpoint = self.provider().get(name)
        if not endpoint:
            raise AuthError(f"the sign-in provider's configuration has no {name}")
        return endpoint

    def sign_out_url(self, return_to: str) -> str | None:
        """Where to send the browser so the provider forgets it too, coming back to
        ``return_to`` afterwards; None if the provider offers no such thing. Without this,
        "sign in again" would let the person straight back in with no password."""
        if self.kind != "oidc":
            return None
        try:
            endpoint = self.provider().get("end_session_endpoint")
        except AuthError:
            return None
        if not endpoint:
            return None
        # The standard asks for post_logout_redirect_uri; Cognito calls it logout_uri.
        cognito = urlsplit(self.issuer).hostname.startswith("cognito-idp.") or bool(
            self.settings.oidc_cognito
        )
        name = "logout_uri" if cognito else "post_logout_redirect_uri"
        separator = "&" if "?" in endpoint else "?"
        return f"{endpoint}{separator}{urlencode({'client_id': self.client_id, name: return_to})}"

    def begin_login(self, redirect_uri: str, **carry: str) -> tuple[str, str]:
        """Start a sign-in: (URL to send the browser to, value for the sign-in cookie).

        ``carry`` (which dashboard the person was after) comes back from finish_login."""
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        query = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "scope": self.settings.oidc_scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge.rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        }
        endpoint = self._endpoint("authorization_endpoint")
        separator = "&" if "?" in endpoint else "?"
        attempt = {"state": state, "nonce": nonce, "verifier": verifier, "carry": carry}
        cookie = jwt.encode(
            {**attempt, "aud": "dashyard-login", "exp": int(time.time()) + 600},
            self._secret,
            algorithm="HS256",
        )
        return f"{endpoint}{separator}{urlencode(query)}", cookie

    def finish_login(self, cookie: str | None, state: str, code: str, redirect_uri: str):
        """Complete a sign-in: returns (who signed in, what begin_login was asked to carry)."""
        try:
            saved = jwt.decode(
                cookie or "", self._secret, algorithms=["HS256"], audience="dashyard-login"
            )
        except jwt.PyJWTError as e:
            raise AuthError("this sign-in attempt has expired; please try again") from e
        if not state or not secrets.compare_digest(state, saved["state"]):
            raise AuthError("the sign-in response does not match the request; please try again")
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": self.client_id,
            "code_verifier": saved["verifier"],
        }
        secret = self.settings.oidc_client_secret
        try:
            trust = self.provider()["trust"]
            url, headers = reach(
                self._endpoint("token_endpoint"), self.issuer, self.settings.oidc_endpoint_url
            )
            response = httpx.post(
                url,
                headers=headers,
                **({"verify": trust} if trust else {}),
                data=form,
                auth=(self.client_id, secret) if secret else None,
                timeout=10,
            )
            response.raise_for_status()
            id_token = response.json()["id_token"]
        except (httpx.HTTPError, ValueError, KeyError) as e:
            raise AuthError(f"the sign-in provider did not complete the sign-in: {e}") from e
        try:
            claims = self._provider_claims(id_token, nonce=saved["nonce"])
        except jwt.PyJWTError as e:
            raise AuthError(f"the sign-in provider returned an invalid token: {e}") from e
        return self._identity(claims), saved["carry"]
