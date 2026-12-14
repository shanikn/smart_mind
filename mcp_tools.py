"""/mcp: the read-only tools a user's own AI assistant (Claude, ChatGPT,
Gemini) uses to answer questions about their Smart Mind notes, e.g. "what do
I need to buy?" or "what's due this week?".

The assistant's model writes the answer; these tools only find the notes
(semantic search over the same ChromaDB vectors the app uses, plus plain text
matching, which also works for Hebrew). Every tool reads the user from the
verified OAuth token (mcp_oauth.py), never from the request.

The *_for(user_id, ...) functions do the work and are tested directly.
"""
import re
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Literal, Optional

import anyio
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations

import mcp_oauth
from agents.clock import local_now
from agents.embedding_model import get_embedding_model
from agents.ingestion import collection
from notepad import get_all_notes, notes_collection
from places import places_collection

MAX_LIMIT = 200
SEARCH_DISTANCE = 1.6  # like agents/relevance.py: farther vectors aren't about the query
KINDS = {"todo": "todo", "errand": "shopping", "idea": "idea", "event": "event"}
Kind = Literal["todo", "shopping", "idea", "event"]
_TIME = re.compile(r"^\d{2}:\d{2}$")

INSTRUCTIONS = """Smart Mind is the user's notes app. Notes have a text, a folder, a kind
(todo, shopping, idea, event), and may have a date, a time and a place where the
app reminds them. Use list_notes with kind="shopping" for "what do I need to buy",
get_due_notes for today/this week, and search_notes for anything else. Notes may
be in Hebrew or English. You can only read notes, not change them."""


# ---- the work ----

def _place_names(user_id: str) -> dict:
    names = {}
    for p in places_collection.find({"user_id": user_id}, {"name": 1, "kind": 1}):
        names[p["_id"]] = p["name"]
        if p.get("kind"):
            names[p["kind"]] = p["name"]
    return names


def _day(value) -> Optional[str]:
    """A stored reminder date as YYYY-MM-DD (the API also accepts other ISO
    forms such as YYYYMMDD), or None if it isn't a date."""
    try:
        return date.fromisoformat(value).isoformat() if value else None
    except (TypeError, ValueError):
        return None


def _describe(doc: dict, places: dict, today: Optional[str] = None) -> dict:
    contexts = doc.get("contexts") or []
    if doc.get("remind_time_explicit") and doc.get("remind_at_hour") is not None:
        time = f"{doc['remind_at_hour']:02d}:{(doc.get('remind_at_minute') or 0):02d}"
    else:
        time = next((c for c in contexts if isinstance(c, str) and _TIME.match(c)), None)
    place_id = doc.get("location_value") or next((c for c in contexts if c in places), None)
    note = {
        "id": doc["_id"],
        "text": doc["content"],
        "kind": KINDS.get(doc.get("category"), doc.get("category")),
        "folder": doc.get("list_name") or "General",
        "date": _day(doc.get("remind_on_date")),
        "time": time,
        "place": places.get(place_id),
        "created": doc["created_at"].date().isoformat() if doc.get("created_at") else None,
    }
    if doc.get("edited_at"):
        note["edited"] = doc["edited_at"].date().isoformat()
    if today is not None:
        note["overdue"] = bool(note["date"] and note["date"] < today)
    return note


def _newest_first(docs: list) -> list:
    return sorted(docs, key=lambda d: d.get("edited_at") or d.get("created_at"), reverse=True)


def _limit(value: int) -> int:
    return max(1, min(int(value), MAX_LIMIT))


def list_notes_for(user_id: str, folder: Optional[str] = None, kind: Optional[str] = None,
                   limit: int = 50) -> dict:
    docs = get_all_notes(user_id=user_id)
    if folder:
        docs = [d for d in docs if (d.get("list_name") or "General").lower() == folder.strip().lower()]
    if kind:
        docs = [d for d in docs if KINDS.get(d.get("category"), d.get("category")) == kind]
    docs = _newest_first(docs)
    places = _place_names(user_id)
    return {"total": len(docs), "notes": [_describe(d, places) for d in docs[:_limit(limit)]]}


def due_notes_for(user_id: str, days: int = 0) -> dict:
    today = local_now().date()
    last = (today + timedelta(days=max(0, min(int(days), 366)))).isoformat()
    docs = [d for d in get_all_notes(user_id=user_id) if (_day(d.get("remind_on_date")) or "9999") <= last]
    places = _place_names(user_id)
    notes = [_describe(d, places, today.isoformat()) for d in docs]
    notes.sort(key=lambda n: (n["date"], n["time"] or "99:99"))
    return {"today": today.isoformat(), "until": last, "notes": notes}


def search_notes_for(user_id: str, query: str, limit: int = 10) -> dict:
    limit = _limit(limit)
    query = (query or "").strip()[:500]
    if not query:
        return {"notes": []}
    # words first: exact text matches (any language)
    found = [d for d in _newest_first(get_all_notes(user_id=user_id))
             if query.lower() in d["content"].lower()]
    seen = {d["_id"] for d in found}
    # then by meaning, from this user's vectors only
    if len(found) < limit and collection.count() > 0:
        embedding = get_embedding_model().encode(query).tolist()
        results = collection.query(
            query_embeddings=[embedding], n_results=min(limit, collection.count()),
            where={"user_id": user_id}, include=["distances"],
        )
        for note_id, distance in zip(results["ids"][0], results["distances"][0]):
            if distance > SEARCH_DISTANCE or note_id in seen:
                continue
            doc = notes_collection.find_one({"_id": note_id, "user_id": user_id})
            if doc:
                found.append(doc)
                seen.add(note_id)
    places = _place_names(user_id)
    return {"notes": [_describe(d, places) for d in found[:limit]]}


# ---- the MCP server ----

mcp = MCPServer(
    "Smart Mind",
    instructions=INSTRUCTIONS,
    website_url="https://shanikn.github.io/smart_notes/privacy-policy.html",
    token_verifier=ProviderTokenVerifier(mcp_oauth.MongoOAuthProvider()),
    auth=AuthSettings(
        issuer_url=mcp_oauth.BASE_URL,
        resource_server_url=mcp_oauth.RESOURCE_URL,
        required_scopes=[mcp_oauth.SCOPE],
        validate_token_resource=True,
    ),
)
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


def _user() -> str:
    token = get_access_token()
    if token is None or not token.subject:
        raise PermissionError("Not signed in to Smart Mind")
    return token.subject


@mcp.tool(title="Search notes", annotations=READ_ONLY)
async def search_notes(query: str, limit: int = 10) -> dict:
    """Find the user's notes about something, by words or meaning
    (e.g. "dentist", "birthday gift", "חלב")."""
    return await anyio.to_thread.run_sync(search_notes_for, _user(), query, limit)


@mcp.tool(title="List notes", annotations=READ_ONLY)
async def list_notes(folder: Optional[str] = None, kind: Optional[Kind] = None, limit: int = 50) -> dict:
    """List the user's notes, newest first. Filter by folder name and/or kind:
    kind="shopping" lists what they need to buy."""
    return await anyio.to_thread.run_sync(list_notes_for, _user(), folder, kind, limit)


@mcp.tool(title="Due notes", annotations=READ_ONLY)
async def get_due_notes(days: int = 0) -> dict:
    """Notes with a date from today until `days` days from now (0 = today),
    plus overdue ones, earliest first. Dates are in the user's time zone."""
    return await anyio.to_thread.run_sync(due_notes_for, _user(), days)


def _build_http_app():
    # the user's assistant calls from its own servers, so no browser Origin /
    # Host checks (those protect servers running on localhost)
    return mcp.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


class _CurrentApp:
    """ASGI app that forwards to the MCP app of the running server. A session
    manager runs only once, so each start (and each test client) builds a
    fresh one in running()."""

    app = None

    async def __call__(self, scope, receive, send):
        if self.app is None:
            response = PlainTextResponse("Starting up, try again", status_code=503)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


_current = _CurrentApp()


def mcp_routes() -> list[Route]:
    """/mcp and its protected-resource metadata, served by the MCP app (which
    checks the token on /mcp itself)."""
    return [
        Route("/mcp", endpoint=_current),
        Route("/.well-known/oauth-protected-resource/mcp", endpoint=_current),
    ]


@asynccontextmanager
async def running():
    """Keep the MCP session manager running while the server is up."""
    _current.app = _build_http_app()
    try:
        async with mcp.session_manager.run():
            yield
    finally:
        _current.app = None
