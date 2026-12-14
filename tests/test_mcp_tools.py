"""The tools an AI assistant uses on /mcp: search, list and due notes. Each
one sees only the notes of the user the token belongs to."""
import asyncio
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

import api.main as main
import mcp_oauth
import mcp_tools
from agents.clock import local_now
from agents.ingestion import ingest_note
from notepad import Note, notes_collection, save_note
from places import places_collection
from tests.support import delete_any

A, B = "tools-user-a", "tools-user-b"
TODAY = local_now().date()


def day(offset: int) -> str:
    return (TODAY + timedelta(days=offset)).isoformat()


def _note(note_id, content, user_id, **fields):
    note = Note(id=note_id, content=content, user_id=user_id, **fields)
    save_note(note)
    ingest_note(note)
    return note


@pytest.fixture(autouse=True)
def notes():
    places_collection.insert_one({"_id": "tools-place-super", "user_id": A, "name": "Supermarket", "kind": None})
    _note("tools-milk", "buy milk and eggs", A, category="errand", list_name="Shopping",
          contexts=["tools-place-super"], location_value="tools-place-super")
    _note("tools-dentist", "dentist appointment", A, category="event", remind_on_date=day(0),
          remind_at_hour=9, remind_at_minute=30, remind_time_explicit=True, contexts=["09:30"])
    _note("tools-report", "send the report", A, category="todo", remind_on_date=day(-2))
    _note("tools-trip", "pack for the trip", A, category="todo", remind_on_date=day(3))
    _note("tools-idea", "app idea: a plant watering timer", A, category="idea", list_name="Ideas")
    _note("tools-hebrew", "לקנות חלב לסבתא", A, category="errand")
    _note("tools-secret", "buy milk for B only", B, category="errand", remind_on_date=day(0))
    yield
    for doc in notes_collection.find({"_id": {"$regex": "^tools-"}}):
        delete_any(doc["_id"])
    places_collection.delete_many({"_id": {"$regex": "^tools-"}})
    for col in (mcp_oauth.clients_collection, mcp_oauth.codes_collection, mcp_oauth.tokens_collection):
        col.delete_many({})


def ids(result) -> list:
    return [n["id"] for n in result["notes"]]


# ---- list_notes ----

def test_list_notes_shows_only_this_users_notes():
    got = ids(mcp_tools.list_notes_for(A))
    assert set(got) == {"tools-milk", "tools-dentist", "tools-report", "tools-trip", "tools-idea", "tools-hebrew"}
    assert ids(mcp_tools.list_notes_for(B)) == ["tools-secret"]


def test_list_notes_by_kind_answers_what_to_buy():
    got = mcp_tools.list_notes_for(A, kind="shopping")
    assert set(ids(got)) == {"tools-milk", "tools-hebrew"}


def test_list_notes_by_folder_any_case():
    assert ids(mcp_tools.list_notes_for(A, folder="ideas")) == ["tools-idea"]


def test_a_note_is_described_plainly():
    milk = next(n for n in mcp_tools.list_notes_for(A)["notes"] if n["id"] == "tools-milk")
    assert milk["text"] == "buy milk and eggs"
    assert milk["kind"] == "shopping"
    assert milk["folder"] == "Shopping"
    assert milk["place"] == "Supermarket"
    dentist = next(n for n in mcp_tools.list_notes_for(A)["notes"] if n["id"] == "tools-dentist")
    assert dentist["date"] == day(0) and dentist["time"] == "09:30"
    # nothing internal leaks out
    assert "user_id" not in milk and "shown_count" not in milk


def test_list_notes_limit():
    result = mcp_tools.list_notes_for(A, limit=2)
    assert len(result["notes"]) == 2 and result["total"] == 6


# ---- get_due_notes ----

def test_due_today_includes_overdue():
    result = mcp_tools.due_notes_for(A, days=0)
    assert result["today"] == day(0)
    assert ids(result) == ["tools-report", "tools-dentist"]  # oldest first
    assert result["notes"][0]["overdue"] is True and result["notes"][1]["overdue"] is False


def test_due_in_the_coming_days():
    assert ids(mcp_tools.due_notes_for(A, days=7)) == ["tools-report", "tools-dentist", "tools-trip"]


def test_due_never_shows_another_users_notes():
    assert "tools-secret" not in ids(mcp_tools.due_notes_for(A, days=0))


# ---- search_notes ----

def test_search_finds_by_meaning():
    assert "tools-milk" in ids(mcp_tools.search_notes_for(A, "groceries"))


def test_search_finds_hebrew_words():
    assert ids(mcp_tools.search_notes_for(A, "חלב"))[0] == "tools-hebrew"


def test_search_never_returns_another_users_notes():
    for query in ("milk", "buy milk for B only"):
        assert "tools-secret" not in ids(mcp_tools.search_notes_for(A, query))


# ---- over HTTP, with a real token ----

def _token_for(user_id) -> str:
    provider = mcp_oauth.MongoOAuthProvider()
    grant = "tools-grant-" + user_id
    return provider._issue("tools-client", user_id, [mcp_oauth.SCOPE], mcp_oauth.RESOURCE_URL, grant).access_token


HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
           "mcp-protocol-version": "2025-06-18"}


def _call(client, token, method, params=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", json=body, headers={**HEADERS, "Authorization": f"Bearer {token}"})


def test_mcp_without_a_token_asks_to_sign_in():
    with TestClient(main.app) as client:
        response = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=HEADERS)
        assert response.status_code == 401
        assert "resource_metadata=" in response.headers["www-authenticate"]
        meta = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert meta["resource"] == mcp_oauth.RESOURCE_URL
        assert meta["authorization_servers"] == [mcp_oauth.BASE_URL]


def test_mcp_lists_read_only_tools():
    with TestClient(main.app) as client:
        tools = _call(client, _token_for(A), "tools/list").json()["result"]["tools"]
        assert {t["name"] for t in tools} == {"search_notes", "list_notes", "get_due_notes"}
        assert all(t["annotations"]["readOnlyHint"] is True for t in tools)


def test_mcp_tool_call_uses_the_tokens_user():
    with TestClient(main.app) as client:
        for user, mine, theirs in ((A, "tools-milk", "tools-secret"), (B, "tools-secret", "tools-milk")):
            response = _call(client, _token_for(user), "tools/call",
                             {"name": "list_notes", "arguments": {"kind": "shopping"}})
            text = response.json()["result"]["content"][0]["text"]
            got = [n["id"] for n in json.loads(text)["notes"]]
            assert mine in got and theirs not in got


def test_mcp_refuses_a_token_for_another_resource():
    provider = mcp_oauth.MongoOAuthProvider()
    token = provider._issue("tools-client", A, [mcp_oauth.SCOPE], "https://other.example.com/mcp", "g").access_token
    with TestClient(main.app) as client:
        assert _call(client, token, "tools/list").status_code == 401


def test_metadata_issuer_matches_exactly():
    with TestClient(main.app) as client:
        assert client.get("/.well-known/oauth-authorization-server").json()["issuer"] == mcp_oauth.BASE_URL


def test_run_helper_is_not_async():
    # the tools run their database work off the event loop
    assert not asyncio.iscoroutinefunction(mcp_tools.list_notes_for)


def test_basic_iso_dates_count_as_the_same_day():
    # the API accepts "YYYYMMDD" too (date.fromisoformat), so compare dates, not strings
    _note("tools-basic-date", "call the bank", A, category="todo", remind_on_date=day(0).replace("-", ""))
    _note("tools-bad-date", "broken date", A, category="todo", remind_on_date="someday")
    result = mcp_tools.due_notes_for(A, days=0)
    assert "tools-basic-date" in ids(result)
    assert "tools-bad-date" not in ids(result)
    basic = next(n for n in result["notes"] if n["id"] == "tools-basic-date")
    assert basic["date"] == day(0) and basic["overdue"] is False
