"""Chat-Endpunkte ueber die echte FastAPI-App: Reihenfolge der Anhaenge,
Gem-Skills im Skills-Dialog, PATCH ohne Teil-Schreiben und Upload-Dateinamen."""
from __future__ import annotations

import asyncio
import os
import tempfile
import uuid

_TMP_DATA_DIR = tempfile.mkdtemp(prefix="pc-test-data-")
os.environ.setdefault("SERVER_TOKEN", "x" * 40)
os.environ.setdefault("DATA_DIR", _TMP_DATA_DIR)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sse_starlette.sse import AppStatus  # noqa: E402

from pocket_claude import db, server  # noqa: E402
from pocket_claude.config import settings  # noqa: E402


@pytest.fixture(scope="module")
def ctx():
    with TestClient(server.app) as client:
        name = f"Tester{uuid.uuid4().hex[:6]}"
        asyncio.run(db.create_user(name, "passwort-3", must_change_password=False))
        r = client.post("/auth/login", json={"username": name, "password": "passwort-3"})
        assert r.status_code == 200, r.text
        yield client, {"Authorization": f"Bearer {r.json()['token']}"}


def _upload(c, h, filename: str) -> dict:
    r = c.post("/attachments", headers=h, files={"file": (filename, b"hallo", "text/plain")})
    assert r.status_code == 200, r.text
    return r.json()


def test_message_attachments_keep_upload_order(ctx):
    # Frueher kamen die Anhaenge in der Reihenfolge der DB-Abfrage zurueck.
    c, h = ctx
    ids = [_upload(c, h, f"{n}.txt")["id"] for n in ("eins", "zwei", "drei", "vier")]
    wanted = [ids[2], ids[0], ids[3], ids[1]]
    cid = c.post("/conversations", headers=h, json={}).json()["id"]
    asyncio.run(db.add_message(cid, role="user", content="x", tokens=1, attachment_ids=wanted))
    detail = c.get(f"/conversations/{cid}", headers=h).json()
    assert [a["id"] for a in detail["messages"][0]["attachments"]] == wanted


def test_delete_conversation_returns_empty_204(ctx):
    c, h = ctx
    cid = c.post("/conversations", headers=h, json={}).json()["id"]
    url = f"/conversations/{cid}"

    deleted = c.delete(url, headers=h)

    assert deleted.status_code == 204
    assert deleted.content == b""
    assert c.get(url, headers=h).status_code == 404


def test_upload_name_with_slash_stays_in_upload_dir(ctx):
    c, h = ctx
    att = _upload(c, h, "bild.png/../../etwas")
    row = asyncio.run(db.get_attachments([att["id"]]))[0]
    path = os.path.realpath(row["path"])
    assert os.path.dirname(path) == os.path.realpath(settings.uploads_dir)
    assert os.path.isfile(path)


def test_download_returns_404_when_attachment_file_is_missing(ctx):
    c, h = ctx
    aid = _upload(c, h, "notiz.txt")["id"]
    url = f"/attachments/{aid}"
    assert c.get(url, headers=h).content == b"hallo"

    row = asyncio.run(db.get_attachment(aid))
    os.unlink(row["path"])

    response = c.get(url, headers=h)
    assert response.status_code == 404
    assert response.json()["detail"] == "Attachment nicht gefunden."


def test_patch_rejects_unknown_model_without_writing(ctx):
    c, h = ctx
    cid = c.post("/conversations", headers=h, json={}).json()["id"]
    r = c.patch(f"/conversations/{cid}", headers=h,
                json={"title": "Neu", "chat_model": "gibt-es-nicht"})
    assert r.status_code == 400
    conv = asyncio.run(db.get_conversation(cid))
    assert conv["title"] != "Neu" and not conv.get("chat_model")
    # Sperren ohne PIN wird abgelehnt, ebenfalls ohne den Titel zu schreiben
    r = c.patch(f"/conversations/{cid}", headers=h, json={"title": "Neu", "locked": True})
    assert r.status_code == 400
    assert asyncio.run(db.get_conversation(cid))["title"] != "Neu"


def test_skills_dialog_shows_gem_skills(ctx):
    # Der Turn nutzt die Gem-Skills; der Dialog muss dasselbe zeigen.
    c, h = ctx
    skills = {"web_search": False, "web_fetch": False, "code_execution": False}
    r = c.post("/me/gems", headers=h,
               json={"name": "Ohne Netz", "instructions": "Sei kurz.", "skills": skills})
    assert r.status_code == 201, r.text
    cid = c.post("/conversations", headers=h, json={"gem_id": r.json()["id"]}).json()["id"]
    got = c.get(f"/conversations/{cid}/skills", headers=h).json()
    assert got["is_override"] is True
    assert got["skills"]["web_search"] is False and got["skills"]["web_fetch"] is False
    # Chat-Override zuruecknehmen faellt auf das Gem zurueck, nicht auf den User
    got = c.put(f"/conversations/{cid}/skills", headers=h, json={"skills": None}).json()
    assert got["skills"]["web_search"] is False


def test_fable_is_hidden_but_existing_chat_keeps_its_model(ctx, monkeypatch):
    c, h = ctx

    async def no_models(**kwargs):
        return []

    async def no_status():
        return []

    monkeypatch.setattr(server.gateways, "list_models", no_models)
    monkeypatch.setattr(server.gateways, "status", no_status)
    assert "fable" not in {m["key"] for m in c.get("/chat/models", headers=h).json()["models"]}
    models = c.get("/chat/models?include=fable", headers=h).json()["models"]
    fable = next(m for m in models if m["key"] == "fable")
    assert fable["family"] == "claude" and "Fable" in fable["label"]
    cid = c.post("/conversations", headers=h, json={}).json()["id"]
    assert c.patch(f"/conversations/{cid}", headers=h, json={"chat_model": "fable"}).status_code == 200
    assert c.get(f"/conversations/{cid}", headers=h).json()["chat_model"] == "fable"


def test_unexpected_stream_error_ends_cleanly_and_allows_next_turn(ctx, monkeypatch):
    # sse-starlette bindet das globale Shutdown-Event an den Loop des Clients.
    # Andere API-Tests laufen in einem eigenen Loop.
    monkeypatch.setattr(AppStatus, "should_exit_event", None)
    c, h = ctx
    cid = c.post("/conversations", headers=h, json={"title": "Streamtest"}).json()["id"]

    async def stream(cid, user_msg_id, **kwargs):
        messages = await db.list_messages(cid)
        if messages[-1]["content"] == "Erster Versuch":
            raise RuntimeError("Simulierter Streamfehler")
        assistant_id = await db.add_message(cid, role="assistant", content="Antwort", tokens=2)
        yield {"type": "delta", "text": "Antwort"}
        yield {"type": "done", "assistant_message_id": assistant_id}

    monkeypatch.setattr(server.claude_engine, "stream_reply", stream)
    url = f"/conversations/{cid}/messages"
    failed = c.post(url, headers=h, json={"content": "Erster Versuch"})
    assert failed.status_code == 200
    assert "event: user_saved" in failed.text
    assert "event: error" in failed.text
    assert "Simulierter Streamfehler" in failed.text
    assert "event: done" not in failed.text

    retried = c.post(url, headers=h, json={"content": "Zweiter Versuch"})
    assert retried.status_code == 200
    assert "event: done" in retried.text
    messages = c.get(f"/conversations/{cid}", headers=h).json()["messages"]
    assert [m["content"] for m in messages] == ["Erster Versuch", "Zweiter Versuch", "Antwort"]


@pytest.mark.parametrize("generated", ["SyntheticTitle", ""])
def test_titles_stay_out_of_logs(ctx, monkeypatch, caplog, generated):
    from unittest.mock import AsyncMock

    c, h = ctx
    cid = c.post("/conversations", headers=h, json={"title": "Neuer Chat"}).json()["id"]
    marker = "SyntheticPrompt"
    monkeypatch.setattr(server.claude_engine, "_cheap_title_model", AsyncMock(return_value="fake"))
    monkeypatch.setattr(server.claude_engine, "oneshot_text", AsyncMock(return_value=generated))

    async def stream(*args, **kwargs):
        yield {"type": "done"}

    monkeypatch.setattr(server.claude_engine, "stream_reply", stream)
    caplog.set_level("DEBUG")
    response = c.post(f"/conversations/{cid}/messages", headers=h, json={"content": marker})
    assert "event: title" in response.text and (generated or marker) in response.text
    assert marker not in caplog.text and "SyntheticTitle" not in caplog.text


def test_waiting_turn_reads_model_and_session_after_preceding_stream(ctx, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    c, h = ctx
    cid = c.post("/conversations", headers=h, json={"title": "Test"}).json()["id"]
    url = f"/conversations/{cid}"
    monkeypatch.setattr(server.claude_engine, "is_allowed_model", lambda key: key in ("a", "b"))
    assert c.patch(url, headers=h, json={"chat_model": "a"}).status_code == 200
    started, waiting = Event(), Event()
    release = asyncio.Event()
    calls = []
    real_lock = server._conv_lock

    def observed_lock(key):
        lock = real_lock(key)
        if lock.locked():
            waiting.set()
        return lock

    async def stream(chat_id, msg_id, **kwargs):
        calls.append((kwargs["default_model"], kwargs["replay_history"]))
        if len(calls) == 1:
            started.set()
            await asyncio.wait_for(release.wait(), 5)
            await db.set_claude_session_id(chat_id, "fake-b")
        yield {"type": "done"}

    monkeypatch.setattr(server, "_conv_lock", observed_lock)
    monkeypatch.setattr(server.claude_engine, "stream_reply", stream)

    def send(model):
        return c.post(url + "/messages", headers=h, json={"content": "test", "model": model})

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(send, "b")
        assert started.wait(5)
        assert c.delete(url, headers=h).status_code == 409
        assert c.post(url + "/rewind", headers=h, json={"message_id": 1}).status_code == 409
        assert c.patch(url, headers=h, json={"chat_model": "a"}).status_code == 409
        assert c.patch(url, headers=h, json={"title": "Changed"}).status_code == 200
        waiting.clear()
        second = pool.submit(send, "a")
        try:
            assert waiting.wait(5)
            assert calls == [("b", False)]
        finally:
            c.portal.call(release.set)
        for response in (first.result(), second.result()):
            assert "event: done" in response.text
    assert calls == [("b", False), ("a", True)]
    conv = asyncio.run(db.get_conversation(cid))
    assert conv["chat_model"] == "a" and conv["claude_session_id"] is None
