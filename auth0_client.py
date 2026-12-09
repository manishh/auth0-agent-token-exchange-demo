"""Small helpers for the two Auth0 calls used in the demo."""
import base64
import hashlib
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

from jwt import PyJWKClient
import jwt
import requests

import config

# Fetches and caches the tenant's public signing keys
_jwks_client = PyJWKClient(f"https://{config.AUTH0_DOMAIN}/.well-known/jwks.json")

TIMEOUT_SECONDS = 30
LOGIN_TIMEOUT_SECONDS = 120     # how long to wait for the user to log in
TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"    # specified by  RFC 8693


def _wait_for_callback(redirect_uri: str) -> dict:
    """Serve one request on the redirect URI and return its query parameters."""
    parsed = urlparse(redirect_uri)
    result = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if urlparse(self.path).path != parsed.path:
                self.send_error(404)
                return
            result.update({k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Login complete. You can close this tab.")

        def log_message(self, *args):
            pass  # keep the terminal quiet

    # Bind to loopback only, so nothing else on the network can reach it
    server = HTTPServer(("127.0.0.1", parsed.port or 80), Handler)
    server.timeout = 1      # wake up every second to check the deadline
    deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
    while not result and time.monotonic() < deadline:
        server.handle_request()
    server.server_close()
    return result


def get_parent_token() -> str:
    """Log the user in with the Authorization Code flow (PKCE) and return the
    parent agent's access token.

    Opens the browser at Auth0's login page, catches the redirect on a local
    server, then trades the code for tokens.
    """
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)

    authorize_url = f"https://{config.AUTH0_DOMAIN}/authorize?" + urlencode({
        "response_type": "code",
        "client_id": config.CLIENT_ID,
        "redirect_uri": config.REDIRECT_URI,
        "audience": config.PARENT_API,
        "scope": "email:read files:read search:web",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    print(f"   Opening the browser to log in. If it does not open, visit:\n   {authorize_url}")
    webbrowser.open(authorize_url)

    params = _wait_for_callback(config.REDIRECT_URI)
    if not params:
        raise RuntimeError("Timed out waiting for the login to complete.")
    if "error" in params:
        raise RuntimeError(
            f"Login failed: {params['error']} {params.get('error_description', '')}"
        )
    if not secrets.compare_digest(params.get("state", ""), state):
        raise RuntimeError("Login failed: state mismatch.")
    if "code" not in params:
        raise RuntimeError("Login failed: no authorization code returned.")

    response = requests.post(
        config.TOKEN_URL,
        json={
            "grant_type": "authorization_code",
            "code": params["code"],
            "redirect_uri": config.REDIRECT_URI,
            "code_verifier": verifier,
            "client_id": config.CLIENT_ID,
            "client_secret": config.CLIENT_SECRET,
        },
        timeout=TIMEOUT_SECONDS,
    )
    if not response.ok:
        raise RuntimeError(
            f"Could not get the parent token ({response.status_code}): {response.text}"
        )
    return response.json()["access_token"]


def exchange_token(subject_token: str, audience: str, scope: str):
    """Call the token exchange grant. Returns (status_code, response_body)."""
    response = requests.post(
        config.TOKEN_URL,
        json={
            "grant_type": TOKEN_EXCHANGE_GRANT,
            "subject_token": subject_token,
            "subject_token_type": config.SUBJECT_TOKEN_TYPE,
            "audience": audience,
            "scope": scope,
            "client_id": config.CLIENT_ID,
            "client_secret": config.CLIENT_SECRET,
        },
        timeout=TIMEOUT_SECONDS,
    )
    return response.status_code, response.json()


def verify_claims(token: str, audience: str) -> dict:
    """Verify the signature, issuer, audience, and expiry, then return the claims."""
    signing_key = _jwks_client.get_signing_key_from_jwt(token)
    return jwt.decode(
        token,
        signing_key.key,
        algorithms=["RS256"],          # always pin the algorithm
        audience=audience,
        issuer=f"https://{config.AUTH0_DOMAIN}/",   # note the trailing slash
        leeway=10,                     # allow a few seconds of clock skew
    )

#  Only for debugging, not for production use:
def decode_claims(token: str) -> dict:
    """Decode a token's claims for display only.

    Signature verification is switched off for debugging purposes. Never use this
    for authorization decisions.
    """
    return jwt.decode(token, options={"verify_signature": False})