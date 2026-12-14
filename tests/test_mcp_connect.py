"""The web side of connecting an AI assistant: the standard OAuth routes
(metadata, /register, /authorize, /token) and the /connect page where the
user signs in to Smart Mind and allows or denies the assistant."""
import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

import api.main as main
import mcp_connect
import mcp_oauth

USER = "connect-test-user"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "a-long-random-pkce-verifier-0123456789-abcdefghijklmnop"
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")

client = TestClient(main.app, follow_redirects=False)


@pytest.fixture(autouse=True)
def signed_in(monkeypatch):
    monkeypatch.setattr(
        mcp_connect, "verify_consent_token",
        lambda id_token: USER if id_token == "good-token" else None,
    )
    yield
    for col in (mcp_oauth.clients_collection, mcp_oauth.requests_collection,
                mcp_oauth.codes_collection, mcp_oauth.tokens_collection):
        col.delete_many({})


def _register(redirect=CLAUDE_CALLBACK, name="Claude"):
    return client.post("/register", json={
        "client_name": name, "redirect_uris": [redirect],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
    })


def _authorize(client_id, state="st-1"):
    return client.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": CLAUDE_CALLBACK,
        "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": state,
        "resource": mcp_oauth.RESOURCE_URL,
    })


def _request_id(client_id, state="st-1"):
    response = _authorize(client_id, state)
    assert response.status_code == 302
    return parse_qs(urlparse(response.headers["location"]).query)["request"][0]


# ---- discovery and registration ----

def test_metadata_describes_this_server():
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"].rstrip("/") == mcp_oauth.BASE_URL
    assert meta["registration_endpoint"] == mcp_oauth.BASE_URL + "/register"
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert "none" in meta["token_endpoint_auth_methods_supported"]
    assert meta["authorization_response_iss_parameter_supported"] is True
    assert meta["scopes_supported"] == ["notes:read"]


def test_claude_can_register_but_a_stranger_cannot():
    assert _register().status_code == 201
    assert _register(redirect="https://evil.example.com/cb").status_code == 400


def test_authorize_sends_the_browser_to_the_connect_page():
    client_id = _register().json()["client_id"]
    response = _authorize(client_id)
    assert response.status_code == 302
    assert response.headers["location"].startswith(mcp_oauth.BASE_URL + "/connect?request=")


# ---- the /connect page ----

def test_connect_page_names_the_assistant_and_where_it_goes():
    client_id = _register(name="Claude <b>").json()["client_id"]
    page = client.get("/connect", params={"request": _request_id(client_id)})
    assert page.status_code == 200
    assert "Claude &lt;b&gt;" in page.text and "Claude <b>" not in page.text
    assert "claude.ai" in page.text
    assert page.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]


def test_connect_page_for_an_unknown_request():
    page = client.get("/connect", params={"request": "nope"})
    assert page.status_code == 400
    assert "expired" in page.text.lower()


def test_approve_needs_a_signed_in_user():
    client_id = _register().json()["client_id"]
    request_id = _request_id(client_id)
    response = client.post("/connect/approve", json={"request": request_id, "id_token": "bad"})
    assert response.status_code == 401
    # still waiting: a failed sign-in doesn't use up the request
    assert mcp_oauth.get_request(request_id) is not None


def test_approve_unknown_request():
    response = client.post("/connect/approve", json={"request": "nope", "id_token": "good-token"})
    assert response.status_code == 400


def test_deny_sends_access_denied_back():
    client_id = _register().json()["client_id"]
    response = client.post("/connect/deny", json={"request": _request_id(client_id, state="s9")})
    redirect = response.json()["redirect"]
    assert redirect.startswith(CLAUDE_CALLBACK)
    query = parse_qs(urlparse(redirect).query)
    assert query["error"] == ["access_denied"] and query["state"] == ["s9"]


# ---- the whole flow ----

def test_full_flow_gives_a_token_for_the_signed_in_user():
    import asyncio
    client_id = _register().json()["client_id"]
    request_id = _request_id(client_id, state="s7")
    redirect = client.post(
        "/connect/approve", json={"request": request_id, "id_token": "good-token"},
    ).json()["redirect"]
    query = parse_qs(urlparse(redirect).query)
    assert redirect.startswith(CLAUDE_CALLBACK)
    assert query["state"] == ["s7"] and query["iss"] == [mcp_oauth.BASE_URL]

    token = client.post("/token", data={
        "grant_type": "authorization_code", "code": query["code"][0], "client_id": client_id,
        "redirect_uri": CLAUDE_CALLBACK, "code_verifier": VERIFIER,
        "resource": mcp_oauth.RESOURCE_URL,
    })
    assert token.status_code == 200, token.text
    body = token.json()
    access = asyncio.run(mcp_oauth.MongoOAuthProvider().load_access_token(body["access_token"]))
    assert access.subject == USER

    refreshed = client.post("/token", data={
        "grant_type": "refresh_token", "refresh_token": body["refresh_token"], "client_id": client_id,
    })
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["refresh_token"] != body["refresh_token"]


def test_wrong_pkce_verifier_is_refused():
    client_id = _register().json()["client_id"]
    redirect = client.post(
        "/connect/approve", json={"request": _request_id(client_id), "id_token": "good-token"},
    ).json()["redirect"]
    code = parse_qs(urlparse(redirect).query)["code"][0]
    token = client.post("/token", data={
        "grant_type": "authorization_code", "code": code, "client_id": client_id,
        "redirect_uri": CLAUDE_CALLBACK, "code_verifier": "x" * 50,
    })
    assert token.status_code == 400


# ---- the consent check is stricter than a normal request ----

def test_consent_token_must_not_be_revoked_or_disabled(monkeypatch):
    import auth
    from firebase_admin import auth as firebase_auth
    calls = []

    def fake_verify(token, check_revoked=False):
        calls.append(check_revoked)
        if token == "revoked":
            raise firebase_auth.RevokedIdTokenError("revoked")
        if token == "disabled":
            raise firebase_auth.UserDisabledError("disabled")
        return {"uid": "consent-user"}

    monkeypatch.setattr(auth, "dev_auth_bypass", False)
    monkeypatch.setattr(auth.auth, "verify_id_token", fake_verify)
    assert auth.verify_consent_token("fine") == "consent-user"
    assert auth.verify_consent_token("revoked") is None
    assert auth.verify_consent_token("disabled") is None
    assert auth.verify_consent_token("") is None
    assert calls and all(calls)  # always asked Firebase to check revocation
