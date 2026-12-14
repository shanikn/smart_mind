"""The web side of connecting an AI assistant (Claude, ChatGPT, Gemini) to a
user's notes:

- the standard OAuth routes from the `mcp` SDK (/.well-known metadata,
  /register, /authorize, /token, /revoke), backed by mcp_oauth.py;
- GET /connect: the page /authorize sends the browser to. The user signs in
  with Firebase (Google, Apple or email, like in the app) and allows or
  denies the assistant;
- POST /connect/approve and /connect/deny, called by that page.

Approving needs a fresh Firebase ID token in the request body, so another
site can't approve on the user's behalf.
"""
import html
import json

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import AnyHttpUrl, BaseModel
from starlette.routing import Route

from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.routes import build_metadata, cors_middleware, create_auth_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions

import mcp_oauth
import ratelimit
from auth import verify_consent_token
from firebase_web_config import FIREBASE_WEB_CONFIG

REGISTRATION = ClientRegistrationOptions(
    enabled=True, valid_scopes=[mcp_oauth.SCOPE], default_scopes=[mcp_oauth.SCOPE],
)
REVOCATION = RevocationOptions(enabled=True)
METADATA_PATH = "/.well-known/oauth-authorization-server"

CONNECT_LIMIT = ratelimit.limiter("connect", [(10, 60)])

# the same public Firebase client config as the app
FIREBASE_CONFIG = FIREBASE_WEB_CONFIG
FIREBASE_SDK = "https://www.gstatic.com/firebasejs/12.10.0"

PAGE_HEADERS = {
    # never inside another site's frame (clickjacking the Allow button)
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    # the request id is in the address
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def oauth_routes() -> list[Route]:
    """The SDK's OAuth routes, with metadata that also says what Claude and
    ChatGPT look for: public clients ("none") and the `iss` parameter."""
    issuer = AnyHttpUrl(mcp_oauth.BASE_URL)
    routes = [
        r for r in create_auth_routes(
            mcp_oauth.MongoOAuthProvider(), issuer,
            client_registration_options=REGISTRATION, revocation_options=REVOCATION,
        )
        if r.path != METADATA_PATH
    ]
    # the plain string keeps the issuer exactly BASE_URL (AnyHttpUrl would add
    # a "/"); clients compare it with authorization_servers and with `iss`
    metadata = build_metadata(mcp_oauth.BASE_URL, None, REGISTRATION, REVOCATION)
    metadata.token_endpoint_auth_methods_supported = ["none", "client_secret_post", "client_secret_basic"]
    metadata.authorization_response_iss_parameter_supported = True
    routes.insert(0, Route(
        METADATA_PATH,
        endpoint=cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"]),
        methods=["GET", "OPTIONS"],
    ))
    return routes


router = APIRouter()


class ApproveRequest(BaseModel):
    request: str
    id_token: str


class DenyRequest(BaseModel):
    request: str


@router.get("/connect", response_class=HTMLResponse, include_in_schema=False)
def connect_page(request: str = Query(..., max_length=100)):
    pending = mcp_oauth.get_request(request)
    if not pending:
        return HTMLResponse(_EXPIRED_PAGE, status_code=400, headers=PAGE_HEADERS)
    page = (
        _PAGE
        .replace("{{CLIENT}}", html.escape(pending["client_name"]))
        .replace("{{HOST}}", html.escape(pending["redirect_host"] or ""))
        .replace("{{REQUEST}}", json.dumps(request))
        .replace("{{FIREBASE_CONFIG}}", json.dumps(FIREBASE_CONFIG))
        .replace("{{SDK}}", FIREBASE_SDK)
    )
    return HTMLResponse(page, headers=PAGE_HEADERS)


@router.post("/connect/approve", include_in_schema=False)
def approve(body: ApproveRequest):
    # checked before the request is used up, so a failed sign-in can retry
    user_id = verify_consent_token(body.id_token)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Please sign in again")
    if ratelimit.enabled() and CONNECT_LIMIT.blocked(user_id):
        raise HTTPException(status_code=429, detail="Too many tries, wait a minute")
    try:
        return {"redirect": mcp_oauth.approve_request(body.request, user_id)}
    except LookupError:
        raise HTTPException(status_code=400, detail="This link expired. Start again from your AI assistant.")


@router.post("/connect/deny", include_in_schema=False)
def deny(body: DenyRequest):
    try:
        return {"redirect": mcp_oauth.deny_request(body.request)}
    except LookupError:
        raise HTTPException(status_code=400, detail="This link expired. Start again from your AI assistant.")


_STYLE = """
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  body { font-family: -apple-system, system-ui, "Segoe UI", Roboto, sans-serif; background: #f6f5f2;
         color: #222; margin: 0; display: flex; justify-content: center; }
  main { max-width: 380px; width: 100%; margin: 48px 16px; background: #fff; border-radius: 16px;
         padding: 28px 24px; box-shadow: 0 2px 12px rgba(0,0,0,.06); }
  h1 { font-size: 20px; margin: 0 0 8px; }
  p { line-height: 1.5; color: #555; }
  button, input { width: 100%; box-sizing: border-box; font-size: 16px; border-radius: 10px;
                  padding: 12px; margin: 6px 0; }
  input { border: 1px solid #ccc; }
  button { border: 1px solid #ccc; background: #fff; cursor: pointer; }
  button.primary { background: #3b5bdb; color: #fff; border-color: #3b5bdb; }
  .hidden { display: none; }
  .error { color: #c92a2a; min-height: 1.5em; }
  .or { text-align: center; color: #999; margin: 10px 0; }
</style>
"""

_EXPIRED_PAGE = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Smart Mind</title>{_STYLE}</head><body><main>
<h1>This link expired</h1>
<p>Go back to your AI assistant and connect Smart Mind again.</p>
</main></body></html>"""

_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Connect Smart Mind</title>""" + _STYLE + """</head><body><main>
<div id="signin">
  <h1>Sign in to Smart Mind</h1>
  <p><b>{{CLIENT}}</b> wants to read your Smart Mind notes. Sign in the same way you do in the app.</p>
  <button id="google">Continue with Google</button>
  <button id="apple">Continue with Apple</button>
  <div class="or">or</div>
  <input id="email" type="email" placeholder="Email" autocomplete="email">
  <input id="password" type="password" placeholder="Password" autocomplete="current-password">
  <button id="emailSignIn" class="primary">Sign in</button>
</div>
<div id="consent" class="hidden">
  <h1>Allow {{CLIENT}}?</h1>
  <p>Signed in as <b id="who"></b>.</p>
  <p>{{CLIENT}} will be able to <b>read</b> your notes (not change or delete them).
     You'll go back to <b>{{HOST}}</b>. You can disconnect it at any time from the assistant.</p>
  <button id="allow" class="primary">Allow</button>
  <button id="deny">Cancel</button>
</div>
<p id="error" class="error"></p>
</main>
<script type="module">
import { initializeApp } from "{{SDK}}/firebase-app.js";
import { getAuth, GoogleAuthProvider, OAuthProvider, signInWithPopup,
         signInWithEmailAndPassword, signOut } from "{{SDK}}/firebase-auth.js";

const REQUEST = {{REQUEST}};
const auth = getAuth(initializeApp({{FIREBASE_CONFIG}}));
const $ = (id) => document.getElementById(id);
let user = null;

function show(error) { $("error").textContent = error || ""; }

function signedIn(result) {
  user = result.user;
  $("who").textContent = user.email || "your account";
  $("signin").classList.add("hidden");
  $("consent").classList.remove("hidden");
  show("");
}

async function tryIt(fn) {
  show("");
  try { signedIn(await fn()); } catch (e) { show("Sign-in failed. Please try again."); }
}

$("google").onclick = () => tryIt(() => signInWithPopup(auth, new GoogleAuthProvider()));
$("apple").onclick = () => tryIt(() => signInWithPopup(auth, new OAuthProvider("apple.com")));
$("emailSignIn").onclick = () => tryIt(() =>
  signInWithEmailAndPassword(auth, $("email").value.trim(), $("password").value));

async function send(path, body) {
  const response = await fetch(path, { method: "POST",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || "Something went wrong");
  return data.redirect;
}

$("allow").onclick = async () => {
  show("");
  try {
    const idToken = await user.getIdToken(true);
    const redirect = await send("/connect/approve", { request: REQUEST, id_token: idToken });
    await signOut(auth);  // don't stay signed in on this browser
    window.location.href = redirect;
  } catch (e) { show(e.message); }
};

$("deny").onclick = async () => {
  try {
    const redirect = await send("/connect/deny", { request: REQUEST });
    await signOut(auth);
    window.location.href = redirect;
  } catch (e) { show(e.message); }
};
</script>
</body></html>"""
