"""The OAuth side of the AI-assistant connector (mcp_oauth.py): Claude,
ChatGPT or Gemini register themselves, the user signs in and allows them, and
the server hands out its own tokens tied to that user. Tokens are stored only
as hashes, codes work once, refresh tokens rotate, and deleting an account
removes its connections."""
import asyncio
import hashlib
import time

import pytest
from pydantic import AnyUrl

import mcp_oauth
from mcp.server.auth.provider import AuthorizationParams, RegistrationError, TokenError
from mcp.shared.auth import OAuthClientInformationFull

USER = "oauth-test-user"
OTHER = "oauth-test-other"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
RESOURCE = mcp_oauth.RESOURCE_URL


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def clean():
    yield
    for col in (mcp_oauth.clients_collection, mcp_oauth.requests_collection,
                mcp_oauth.codes_collection, mcp_oauth.tokens_collection,
                mcp_oauth.closed_users_collection):
        col.delete_many({})


@pytest.fixture
def provider():
    return mcp_oauth.MongoOAuthProvider()


def _client(client_id="client-1", redirect=CLAUDE_CALLBACK, name="Claude"):
    return OAuthClientInformationFull(
        client_id=client_id, client_name=name, redirect_uris=[AnyUrl(redirect)],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"], response_types=["code"],
    )


def _params(state="st", resource=RESOURCE):
    return AuthorizationParams(
        state=state, scopes=["notes:read"], code_challenge="challenge",
        redirect_uri=AnyUrl(CLAUDE_CALLBACK), redirect_uri_provided_explicitly=True,
        resource=resource,
    )


def _request_id(url: str) -> str:
    return url.split("request=", 1)[1]


def _signed_in_tokens(provider, uid=USER):
    """Register, authorize, approve as uid and exchange the code."""
    client = _client()
    run(provider.register_client(client))
    request_id = _request_id(run(provider.authorize(client, _params())))
    redirect = mcp_oauth.approve_request(request_id, uid)
    code = redirect.split("code=", 1)[1].split("&", 1)[0]
    loaded = run(provider.load_authorization_code(client, code))
    return client, run(provider.exchange_authorization_code(client, loaded))


# ---- client registration ----

@pytest.mark.parametrize("redirect", [
    "https://claude.ai/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/abc123",
    "http://localhost:3118/callback",
    "http://127.0.0.1:7777/oauth/callback",
])
def test_known_assistants_can_register(provider, redirect):
    client = _client(redirect=redirect)
    run(provider.register_client(client))
    assert run(provider.get_client("client-1")).client_id == "client-1"


@pytest.mark.parametrize("redirect", [
    "https://evil.example.com/callback",
    "https://claude.ai.evil.com/api/mcp/auth_callback",
    "http://claude.ai/api/mcp/auth_callback",
    "https://chatgpt.com/somewhere-else",
])
def test_unknown_redirects_are_refused(provider, redirect):
    with pytest.raises(RegistrationError):
        run(provider.register_client(_client(redirect=redirect)))
    assert run(provider.get_client("client-1")) is None


# ---- authorize: waits for the user to sign in ----

def test_authorize_sends_the_user_to_the_sign_in_page(provider):
    client = _client()
    run(provider.register_client(client))
    url = run(provider.authorize(client, _params()))
    assert url.startswith(mcp_oauth.BASE_URL + "/connect?request=")
    pending = mcp_oauth.get_request(_request_id(url))
    assert pending["client_name"] == "Claude"
    assert pending["redirect_host"] == "claude.ai"


def test_authorize_refuses_another_resource(provider):
    client = _client()
    run(provider.register_client(client))
    from mcp.server.auth.provider import AuthorizeError
    with pytest.raises(AuthorizeError):
        run(provider.authorize(client, _params(resource="https://other.example.com/mcp")))


def test_approving_redirects_back_with_code_state_and_issuer(provider):
    client = _client()
    run(provider.register_client(client))
    request_id = _request_id(run(provider.authorize(client, _params(state="xyz"))))
    redirect = mcp_oauth.approve_request(request_id, USER)
    assert redirect.startswith(CLAUDE_CALLBACK + "?")
    assert "state=xyz" in redirect
    assert "iss=" in redirect  # RFC 9207, ChatGPT needs it
    # the request is used up
    assert mcp_oauth.get_request(request_id) is None
    with pytest.raises(LookupError):
        mcp_oauth.approve_request(request_id, USER)


def test_denying_redirects_back_with_access_denied(provider):
    client = _client()
    run(provider.register_client(client))
    request_id = _request_id(run(provider.authorize(client, _params(state="xyz"))))
    redirect = mcp_oauth.deny_request(request_id)
    assert "error=access_denied" in redirect and "state=xyz" in redirect
    assert mcp_oauth.get_request(request_id) is None


# ---- codes and tokens ----

def test_code_gives_tokens_for_the_signed_in_user(provider):
    _, tokens = _signed_in_tokens(provider)
    access = run(provider.load_access_token(tokens.access_token))
    assert access.subject == USER
    assert access.resource == RESOURCE
    assert access.scopes == ["notes:read"]
    assert tokens.refresh_token


def test_code_works_only_once(provider):
    client = _client()
    run(provider.register_client(client))
    request_id = _request_id(run(provider.authorize(client, _params())))
    code = mcp_oauth.approve_request(request_id, USER).split("code=", 1)[1].split("&", 1)[0]
    loaded = run(provider.load_authorization_code(client, code))
    run(provider.exchange_authorization_code(client, loaded))
    assert run(provider.load_authorization_code(client, code)) is None
    with pytest.raises(TokenError):
        run(provider.exchange_authorization_code(client, loaded))


def test_code_belongs_to_its_client(provider):
    client = _client()
    run(provider.register_client(client))
    other = _client(client_id="client-2")
    run(provider.register_client(other))
    request_id = _request_id(run(provider.authorize(client, _params())))
    code = mcp_oauth.approve_request(request_id, USER).split("code=", 1)[1].split("&", 1)[0]
    assert run(provider.load_authorization_code(other, code)) is None


def test_only_hashes_are_stored(provider):
    _, tokens = _signed_in_tokens(provider)
    raw = {tokens.access_token, tokens.refresh_token}
    for doc in mcp_oauth.tokens_collection.find({}):
        assert doc["_id"] not in raw
    digest = hashlib.sha256(tokens.access_token.encode()).hexdigest()
    assert mcp_oauth.tokens_collection.find_one({"_id": digest})["user_id"] == USER


def test_unknown_or_expired_access_token_is_refused(provider):
    assert run(provider.load_access_token("nope")) is None
    _, tokens = _signed_in_tokens(provider)
    digest = hashlib.sha256(tokens.access_token.encode()).hexdigest()
    mcp_oauth.tokens_collection.update_one({"_id": digest}, {"$set": {"expires_at_ts": time.time() - 1}})
    assert run(provider.load_access_token(tokens.access_token)) is None


def test_refresh_rotates_both_tokens(provider):
    client, tokens = _signed_in_tokens(provider)
    old_refresh = run(provider.load_refresh_token(client, tokens.refresh_token))
    new = run(provider.exchange_refresh_token(client, old_refresh, ["notes:read"]))
    assert new.refresh_token != tokens.refresh_token
    assert run(provider.load_refresh_token(client, tokens.refresh_token)) is None
    assert run(provider.load_access_token(tokens.access_token)) is None
    assert run(provider.load_access_token(new.access_token)).subject == USER
    # replaying the old refresh token fails
    with pytest.raises(TokenError):
        run(provider.exchange_refresh_token(client, old_refresh, ["notes:read"]))


def test_revoke_removes_the_whole_connection(provider):
    client, tokens = _signed_in_tokens(provider)
    access = run(provider.load_access_token(tokens.access_token))
    run(provider.revoke_token(access))
    assert run(provider.load_access_token(tokens.access_token)) is None
    assert run(provider.load_refresh_token(client, tokens.refresh_token)) is None


def test_deleting_a_user_removes_only_their_connections(provider):
    _, mine = _signed_in_tokens(provider, USER)
    _, theirs = _signed_in_tokens(provider, OTHER)
    mcp_oauth.delete_user_grants(USER)
    assert run(provider.load_access_token(mine.access_token)) is None
    assert run(provider.load_access_token(theirs.access_token)).subject == OTHER


def test_deleting_the_account_disconnects_assistants(provider, monkeypatch):
    from fastapi.testclient import TestClient
    import api.main as main
    monkeypatch.setattr(main, "get_user_id", lambda authorization: USER if authorization else None)
    monkeypatch.setattr(main, "delete_firebase_user", lambda uid: "deleted")
    _, tokens = _signed_in_tokens(provider, USER)
    response = TestClient(main.app).delete("/account", headers={"Authorization": "Bearer x"})
    assert response.status_code == 200
    assert run(provider.load_access_token(tokens.access_token)) is None


def test_no_tokens_after_the_account_is_deleted(provider):
    # a code exchange or refresh that was already running when the account was
    # deleted must not leave a working connection behind
    client, _ = _signed_in_tokens(provider, USER)
    mcp_oauth.delete_user_grants(USER)
    with pytest.raises(TokenError):
        provider._issue(client.client_id, USER, ["notes:read"], RESOURCE, grant_id="late")
    # and tokens that slipped in anyway are refused
    late = mcp_oauth.MongoOAuthProvider.__new__(mcp_oauth.MongoOAuthProvider)
    mcp_oauth.closed_users_collection.delete_one({"_id": USER})
    tokens = late._issue(client.client_id, USER, ["notes:read"], RESOURCE, grant_id="late")
    mcp_oauth.closed_users_collection.insert_one({"_id": USER})
    assert run(provider.load_access_token(tokens.access_token)) is None
    assert run(provider.load_refresh_token(client, tokens.refresh_token)) is None
