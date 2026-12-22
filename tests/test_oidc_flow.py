"""The whole OIDC login with the real client library against a small provider with signed ID tokens.
All other tests replace the provider's answer, so they do not notice when an update of Authlib gets stricter."""
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The OIDC settings are read at import, so the app runs in its own process
LOGIN = """
import urllib.request
import app as entry
entry.run_migrations()
entry.app.config["PROPAGATE_EXCEPTIONS"] = True
client = entry.app.test_client()
answer = urllib.request.urlopen(client.get("/auth/login").location).read().decode()
print(client.get("/auth/callback?" + answer).status_code, client.get("/admin").status_code)
"""


@pytest.fixture
def provider():
    """Returns a function (issuer in the discovery document or None for its own address) -> address."""
    key = RSAKey.generate_key(2048, {"kid": "test", "use": "sig"})
    servers = []

    def _start(issuer=None):
        state = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, body):
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

            def do_GET(self):
                url = urlsplit(self.path)
                if url.path == "/authorize":         # answers with the query string for the callback
                    query = parse_qs(url.query)
                    state["nonce"] = query["nonce"][0]
                    self._send(f"code=test&state={query['state'][0]}")
                elif url.path == "/jwks":
                    self._send(json.dumps(KeySet([key]).as_dict(private=False)))
                else:
                    self._send(json.dumps({
                        "issuer": issuer or address, "authorization_endpoint": f"{address}/authorize",
                        "token_endpoint": f"{address}/token", "jwks_uri": f"{address}/jwks",
                        "id_token_signing_alg_values_supported": ["RS256"]}))

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                now = int(time.time())
                claims = {"iss": issuer or address, "sub": "kim", "aud": "newskill", "iat": now, "exp": now + 60,
                          "nonce": state["nonce"], "email": "kim@example.com", "name": "Kim", "groups": ["admin"]}
                self._send(json.dumps({"access_token": "test", "token_type": "Bearer", "expires_in": 60,
                                       "id_token": jwt.encode({"alg": "RS256", "kid": "test"}, claims, key)}))

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        address = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return address

    yield _start
    for server in servers:
        server.shutdown()
        server.server_close()


def log_in(tmp_path, address, **env):
    env = {**os.environ, "OIDC_CLIENT_ID": "newskill", "OIDC_DISCOVERY_URL": f"{address}/.well-known/openid-configuration",
           "DATABASE_URL": f"sqlite:///{tmp_path}/t.db", "BRANDING_DIR": f"{tmp_path}/b", "UPLOADS_DIR": f"{tmp_path}/u", **env}
    return subprocess.run([sys.executable, "-c", LOGIN], cwd=ROOT, env=env, capture_output=True, text=True, check=False)


def test_login(provider, tmp_path):
    out = log_in(tmp_path, provider())
    assert out.stdout.split() == ["302", "200"], out.stderr


def test_provider_behind_an_internal_address_needs_oidc_issuer(provider, tmp_path):
    address = provider(issuer="https://auth.example.com")
    assert "MismatchingIssuerError" in log_in(tmp_path, address).stderr
    out = log_in(tmp_path, address, OIDC_ISSUER="https://auth.example.com")
    assert out.stdout.split() == ["302", "200"], out.stderr
