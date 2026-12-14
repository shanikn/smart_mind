"""OAuth for the AI-assistant connector (/mcp): lets a user connect their own
Claude, ChatGPT or Gemini to their Smart Mind notes.

Firebase can't hand out tokens to other apps, so this server is the OAuth
authorization server itself. The official `mcp` SDK serves the standard
routes (/register, /authorize, /token, metadata); this module is the storage
behind them, in MongoDB:

- oauth_clients:  assistants that registered themselves (Dynamic Client
                  Registration). Only known redirect addresses are accepted.
- oauth_requests: an /authorize that waits for the user to sign in on our
                  /connect page and allow it (10 minutes).
- oauth_codes:    one-time codes after the user allowed it (5 minutes).
- oauth_tokens:   access (1 hour) and refresh (180 days) tokens. Only SHA-256
                  hashes are stored. One sign-in = one "grant"; refreshing
                  replaces the grant's tokens, revoking removes them all.
"""
import hashlib
import os
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

from pymongo import ReturnDocument

from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
    RefreshToken, RegistrationError, TokenError, construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from notepad import db

# the public address of this server, e.g. https://….azurewebsites.net
BASE_URL = os.getenv(
    "PUBLIC_BASE_URL",
    "https://contextmind-api-hngzd9ewbzg5cxhm.israelcentral-01.azurewebsites.net",
).rstrip("/")
RESOURCE_URL = BASE_URL + "/mcp"
SCOPE = "notes:read"

REQUEST_SECONDS = 10 * 60
CODE_SECONDS = 5 * 60
ACCESS_SECONDS = 60 * 60
# each refresh starts a new period, so a connection used at least once in
# this time stays connected for good
REFRESH_SECONDS = 180 * 24 * 3600

clients_collection = db["oauth_clients"]
requests_collection = db["oauth_requests"]
codes_collection = db["oauth_codes"]
tokens_collection = db["oauth_tokens"]
# users who deleted their account: never issue or accept their tokens again
closed_users_collection = db["oauth_closed_users"]

# where an assistant may send the user back after they allow it
_ALLOWED_REDIRECTS = [
    re.compile(r"^https://claude\.ai/api/mcp/auth_callback$"),
    re.compile(r"^https://chatgpt\.com/connector_platform_oauth_redirect$"),
    re.compile(r"^https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]+$"),
    # Claude Code, Gemini CLI and other apps on the user's own computer
    re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d+)?/[A-Za-z0-9/_-]*$"),
]


def ensure_oauth_indexes():
    """Idempotent. MongoDB drops expired requests, codes and tokens itself."""
    for col in (requests_collection, codes_collection, tokens_collection):
        col.create_index("expires_at", expireAfterSeconds=0)
    tokens_collection.create_index("user_id")
    tokens_collection.create_index("grant_id")


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _expiry(seconds: int) -> tuple[float, datetime]:
    """(unix time, datetime for the TTL index)."""
    ts = time.time() + seconds
    return ts, datetime.fromtimestamp(ts, timezone.utc)


def _closed(user_id: str) -> bool:
    return closed_users_collection.count_documents({"_id": user_id}, limit=1) > 0


def redirect_allowed(uri: str) -> bool:
    return any(p.match(uri) for p in _ALLOWED_REDIRECTS)


# ---- the /connect page's side ----

def get_request(request_id: str) -> Optional[dict]:
    """A waiting authorization, or None if unknown or expired."""
    doc = requests_collection.find_one({"_id": request_id})
    if not doc or doc["expires_at_ts"] < time.time():
        return None
    return doc


def _take_request(request_id: str) -> dict:
    doc = requests_collection.find_one_and_delete({"_id": request_id})
    if not doc or doc["expires_at_ts"] < time.time():
        raise LookupError("unknown or expired request")
    return doc


def approve_request(request_id: str, user_id: str) -> str:
    """The signed-in user allowed the assistant: make a one-time code and
    return the address to send the browser back to."""
    req = _take_request(request_id)
    code = secrets.token_urlsafe(32)
    ts, dt = _expiry(CODE_SECONDS)
    codes_collection.insert_one({
        "_id": _hash(code), "client_id": req["client_id"], "user_id": user_id,
        "scopes": req["scopes"], "code_challenge": req["code_challenge"],
        "redirect_uri": req["redirect_uri"],
        "redirect_uri_provided_explicitly": req["redirect_uri_provided_explicitly"],
        "resource": req["resource"], "expires_at_ts": ts, "expires_at": dt,
    })
    return construct_redirect_uri(req["redirect_uri"], code=code, state=req["state"], iss=BASE_URL)


def deny_request(request_id: str) -> str:
    req = _take_request(request_id)
    return construct_redirect_uri(
        req["redirect_uri"], error="access_denied", state=req["state"], iss=BASE_URL,
    )


def delete_user_grants(user_id: str) -> int:
    """Disconnects every assistant of this user (account deletion). The user
    is marked closed first, so a code exchange or refresh that is already
    running can't leave a working connection behind (Firebase never reuses
    a uid)."""
    closed_users_collection.update_one(
        {"_id": user_id}, {"$set": {"closed_at": datetime.now(timezone.utc)}}, upsert=True,
    )
    codes_collection.delete_many({"user_id": user_id})
    return tokens_collection.delete_many({"user_id": user_id}).deleted_count


# ---- the provider the mcp SDK calls ----

class MongoOAuthProvider:
    """OAuthAuthorizationServerProvider backed by MongoDB."""

    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        doc = clients_collection.find_one({"_id": client_id})
        if not doc:
            return None
        return OAuthClientInformationFull.model_validate_json(doc["info"])

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        if not uris or not all(redirect_allowed(u) for u in uris):
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="Smart Mind connects only to Claude, ChatGPT, Gemini and apps on your computer",
            )
        clients_collection.replace_one(
            {"_id": client_info.client_id},
            {"_id": client_info.client_id, "info": client_info.model_dump_json(),
             "created_at": datetime.now(timezone.utc)},
            upsert=True,
        )

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != RESOURCE_URL:
            raise AuthorizeError(error="invalid_target", error_description="unknown resource")
        request_id = secrets.token_urlsafe(24)
        ts, dt = _expiry(REQUEST_SECONDS)
        redirect_uri = str(params.redirect_uri)
        requests_collection.insert_one({
            "_id": request_id, "client_id": client.client_id,
            "client_name": client.client_name or "An AI assistant",
            "redirect_uri": redirect_uri, "redirect_host": urlparse(redirect_uri).hostname,
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "state": params.state, "scopes": [SCOPE],
            "code_challenge": params.code_challenge, "resource": RESOURCE_URL,
            "expires_at_ts": ts, "expires_at": dt,
        })
        return f"{BASE_URL}/connect?request={request_id}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[AuthorizationCode]:
        doc = codes_collection.find_one({"_id": _hash(authorization_code)})
        if not doc or doc["client_id"] != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code, scopes=doc["scopes"], expires_at=doc["expires_at_ts"],
            client_id=doc["client_id"], code_challenge=doc["code_challenge"],
            redirect_uri=doc["redirect_uri"],
            redirect_uri_provided_explicitly=doc["redirect_uri_provided_explicitly"],
            resource=doc["resource"], subject=doc["user_id"],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # delete first: a code works once, even when two requests race
        doc = codes_collection.find_one_and_delete({"_id": _hash(authorization_code.code)})
        if not doc or doc["client_id"] != client.client_id:
            raise TokenError(error="invalid_grant", error_description="code already used")
        return self._issue(client.client_id, doc["user_id"], doc["scopes"], doc["resource"],
                           grant_id=secrets.token_urlsafe(16))

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[RefreshToken]:
        doc = self._find(refresh_token, "refresh")
        if not doc or doc["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token, client_id=doc["client_id"], scopes=doc["scopes"],
            expires_at=int(doc["expires_at_ts"]), resource=doc["resource"], subject=doc["user_id"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        doc = tokens_collection.find_one_and_delete(
            {"_id": _hash(refresh_token.token), "kind": "refresh"},
            return_document=ReturnDocument.BEFORE,
        )
        if not doc or doc["client_id"] != client.client_id:
            raise TokenError(error="invalid_grant", error_description="refresh token no longer valid")
        # rotate: the grant's old access token stops working too
        tokens_collection.delete_many({"grant_id": doc["grant_id"]})
        return self._issue(client.client_id, doc["user_id"], scopes or doc["scopes"],
                           doc["resource"], grant_id=doc["grant_id"])

    async def load_access_token(self, token: str) -> Optional[AccessToken]:
        doc = self._find(token, "access")
        if not doc:
            return None
        return AccessToken(
            token=token, client_id=doc["client_id"], scopes=doc["scopes"],
            expires_at=int(doc["expires_at_ts"]), resource=doc["resource"], subject=doc["user_id"],
        )

    async def revoke_token(self, token) -> None:
        doc = tokens_collection.find_one({"_id": _hash(token.token)})
        if doc:
            tokens_collection.delete_many({"grant_id": doc["grant_id"]})

    # ---- helpers ----

    def _find(self, token: str, kind: str) -> Optional[dict]:
        doc = tokens_collection.find_one({"_id": _hash(token), "kind": kind})
        if not doc or doc["expires_at_ts"] < time.time() or _closed(doc["user_id"]):
            return None
        return doc

    def _issue(self, client_id, user_id, scopes, resource, grant_id) -> OAuthToken:
        if _closed(user_id):
            raise TokenError(error="invalid_grant", error_description="account deleted")
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        common = {"client_id": client_id, "user_id": user_id, "scopes": scopes,
                  "resource": resource, "grant_id": grant_id}
        a_ts, a_dt = _expiry(ACCESS_SECONDS)
        r_ts, r_dt = _expiry(REFRESH_SECONDS)
        tokens_collection.insert_many([
            {"_id": _hash(access), "kind": "access", "expires_at_ts": a_ts, "expires_at": a_dt, **common},
            {"_id": _hash(refresh), "kind": "refresh", "expires_at_ts": r_ts, "expires_at": r_dt, **common},
        ])
        return OAuthToken(
            access_token=access, token_type="Bearer", expires_in=ACCESS_SECONDS,
            refresh_token=refresh, scope=" ".join(scopes),
        )
