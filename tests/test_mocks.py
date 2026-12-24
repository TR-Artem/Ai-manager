"""Тесты моков Wazzup и Битрикс24 (SQLite, fault injection)."""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import mocks.bitrix24.main as bitrix_main
import mocks.wazzup.main as wazzup_main


class _FakeResponse:
    def __init__(self, status_code: int, payload=None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _WazzupEnv:
    def __init__(self, tmp_path, monkeypatch, secret: str = "test-webhook-secret") -> None:
        self.db_path = str(tmp_path / "wazzup.sqlite3")
        self.secret = secret
        monkeypatch.setenv("WEBHOOK_SECRET", secret)
        monkeypatch.setenv("API_WEBHOOK_URL", "http://api.test/api/v1/webhooks/wazzup")
        monkeypatch.setenv("WEBHOOK_TIMEOUT_SECONDS", "2")
        self.app = wazzup_main.create_app(db_path=self.db_path)


@pytest.fixture()
def wazzup_app(tmp_path, monkeypatch):
    env = _WazzupEnv(tmp_path, monkeypatch)
    return env.app


def test_wazzup_health(wazzup_app) -> None:
    client = TestClient(wazzup_app)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "mock-wazzup"}


def test_wazzup_event_generation_delivery_and_redelivery(wazzup_app, monkeypatch) -> None:
    calls: list[dict] = []

    def fake_post(url, content, headers, timeout):
        calls.append({"url": url, "content": content, "headers": headers, "timeout": timeout})
        if len(calls) == 1:
            return _FakeResponse(202, {"status": "accepted", "raw_event_id": "r1"})
        return _FakeResponse(200, {"status": "duplicate", "raw_event_id": "r1"})

    monkeypatch.setattr(wazzup_main.httpx, "post", fake_post)
    client = TestClient(wazzup_app)

    response = client.post(
        "/mock/wazzup/events",
        json={
            "channel": "telegram",
            "chat_id": "tg-1",
            "text": "Здравствуйте, выставите счёт",
            "author": {"id": "client-1", "name": "Иван"},
        },
    )
    assert response.status_code == 201
    body = response.json()
    event = body["event"]
    delivery = body["delivery"]
    assert event["event_id"].startswith("evt_")
    assert event["message_id"].startswith("msg_")
    assert event["channel"] == "telegram"
    assert event["chat_id"] == "tg-1"
    assert event["direction"] == "inbound"
    assert event["type"] == "text"
    assert event["chat_type"] == "group"
    assert event["attachments"] == []
    assert event["timestamp"].endswith("Z")
    assert delivery == {
        "ok": True,
        "status_code": 202,
        "response": {"status": "accepted", "raw_event_id": "r1"},
        "error": None,
    }

    assert len(calls) == 1
    call = calls[0]
    expected_body = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert call["content"] == expected_body
    assert call["url"] == "http://api.test/api/v1/webhooks/wazzup"
    assert call["timeout"] == 2.0
    expected_signature = hmac.new(
        b"test-webhook-secret", call["content"], hashlib.sha256
    ).hexdigest()
    assert call["headers"]["X-Webhook-Signature"] == expected_signature

    event_id = event["event_id"]
    detail = client.get(f"/mock/wazzup/events/{event_id}")
    assert detail.status_code == 200
    assert len(detail.json()["deliveries"]) == 1

    redeliver = client.post(f"/mock/wazzup/events/{event_id}/redeliver")
    assert redeliver.status_code == 200
    redeliver_body = redeliver.json()
    assert redeliver_body["event_id"] == event_id
    assert redeliver_body["delivery"]["status_code"] == 200
    assert redeliver_body["delivery"]["ok"] is True
    assert len(calls) == 2
    assert calls[1]["content"] == calls[0]["content"]
    assert calls[1]["headers"]["X-Webhook-Signature"] == call["headers"]["X-Webhook-Signature"]
    detail_after = client.get(f"/mock/wazzup/events/{event_id}")
    assert len(detail_after.json()["deliveries"]) == 2

    listed = client.get("/mock/wazzup/events", params={"channel": "telegram", "chat_id": "tg-1"})
    assert listed.status_code == 200
    assert len(listed.json()["events"]) == 1
    assert client.get("/mock/wazzup/events", params={"channel": "max"}).json()["events"] == []
    assert client.get("/mock/wazzup/events/evt_missing").status_code == 404
    assert client.post("/mock/wazzup/events/evt_missing/redeliver").status_code == 404


def test_wazzup_event_unavailable_api_records_failed_delivery(wazzup_app, monkeypatch) -> None:
    def fake_post(url, content, headers, timeout):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(wazzup_main.httpx, "post", fake_post)
    client = TestClient(wazzup_app)
    response = client.post(
        "/mock/wazzup/events",
        json={"channel": "max", "chat_id": "max-1", "text": "Тест"},
    )
    assert response.status_code == 201
    delivery = response.json()["delivery"]
    assert delivery["ok"] is False
    assert delivery["status_code"] is None
    assert delivery["response"] is None
    assert "connection refused" in delivery["error"]
    event_id = response.json()["event"]["event_id"]
    detail = client.get(f"/mock/wazzup/events/{event_id}").json()
    assert detail["deliveries"][0]["ok"] is False


def test_wazzup_event_validation_errors(wazzup_app) -> None:
    client = TestClient(wazzup_app)
    bad_channel = client.post(
        "/mock/wazzup/events",
        json={"channel": "whatsapp", "chat_id": "c1", "text": "x"},
    )
    assert bad_channel.status_code == 422
    empty_chat = client.post(
        "/mock/wazzup/events",
        json={"channel": "telegram", "chat_id": "", "text": "x"},
    )
    assert empty_chat.status_code == 422
    naive_ts = client.post(
        "/mock/wazzup/events",
        json={
            "channel": "telegram",
            "chat_id": "c1",
            "text": "x",
            "timestamp": "2026-01-01T12:00:00",
        },
    )
    assert naive_ts.status_code == 422


def test_wazzup_outbound_messages_and_fault_injection(wazzup_app) -> None:
    client = TestClient(wazzup_app)
    faults = client.get("/mock/wazzup/faults")
    assert faults.status_code == 200
    assert faults.json() == {"fail_next_outbound": 0, "status_code": 503}

    set_faults = client.post(
        "/mock/wazzup/faults",
        json={"fail_next_outbound": 1, "status_code": 503},
    )
    assert set_faults.status_code == 200
    assert client.get("/mock/wazzup/faults").json()["fail_next_outbound"] == 1

    failed = client.post(
        "/mock/wazzup/messages",
        json={"channel": "telegram", "chat_id": "tg-1", "text": "Ответ"},
    )
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "injected_failure"
    assert client.get("/mock/wazzup/faults").json()["fail_next_outbound"] == 0

    accepted = client.post(
        "/mock/wazzup/messages",
        json={"channel": "telegram", "chat_id": "tg-1", "text": "Ответ", "message_type": "text"},
    )
    assert accepted.status_code == 201
    accepted_body = accepted.json()
    assert accepted_body["message_id"].startswith("wz_")
    assert accepted_body["status"] == "accepted"

    listed = client.get("/mock/wazzup/messages", params={"chat_id": "tg-1"})
    assert listed.status_code == 200
    messages = listed.json()["messages"]
    assert len(messages) == 1
    assert messages[0]["text"] == "Ответ"
    assert messages[0]["message_type"] == "text"

    client.post("/mock/wazzup/faults", json={"fail_next_outbound": 5, "status_code": 500})
    client.post("/mock/wazzup/faults", json={"fail_next_outbound": 0, "status_code": 503})
    assert client.get("/mock/wazzup/faults").json() == {
        "fail_next_outbound": 0,
        "status_code": 503,
    }


def test_wazzup_outbound_idempotency_key_deduplicates(wazzup_app) -> None:
    client = TestClient(wazzup_app)
    payload = {
        "channel": "telegram",
        "chat_id": "tg-1",
        "text": "Подтверждение",
        "message_type": "text",
        "idempotency_key": "outbound:case-1:confirmation",
    }
    first = client.post("/mock/wazzup/messages", json=payload)
    assert first.status_code == 201
    first_body = first.json()
    assert first_body["status"] == "accepted"
    assert first_body["message_id"].startswith("wz_")

    second = client.post("/mock/wazzup/messages", json=payload)
    assert second.status_code == 200
    assert second.json() == {"message_id": first_body["message_id"], "status": "duplicate"}

    listed = client.get("/mock/wazzup/messages", params={"chat_id": "tg-1"}).json()["messages"]
    assert len(listed) == 1
    assert listed[0]["idempotency_key"] == "outbound:case-1:confirmation"

    # Повтор с тем же ключом не расходует инъекцию сбоя.
    client.post("/mock/wazzup/faults", json={"fail_next_outbound": 1, "status_code": 503})
    repeat = client.post("/mock/wazzup/messages", json=payload)
    assert repeat.status_code == 200
    assert repeat.json()["status"] == "duplicate"
    assert client.get("/mock/wazzup/faults").json()["fail_next_outbound"] == 1

    other = client.post(
        "/mock/wazzup/messages",
        json={**payload, "chat_id": "tg-2", "idempotency_key": "another-key"},
    )
    assert other.status_code == 503
    client.post("/mock/wazzup/faults", json={"fail_next_outbound": 0, "status_code": 503})
    created = client.post(
        "/mock/wazzup/messages",
        json={**payload, "idempotency_key": "key-2"},
    )
    assert created.status_code == 201
    assert created.json()["message_id"] != first_body["message_id"]


def test_wazzup_reset_clears_state(wazzup_app, monkeypatch) -> None:
    monkeypatch.setattr(
        wazzup_main.httpx,
        "post",
        lambda url, content, headers, timeout: _FakeResponse(202, {"status": "accepted"}),
    )
    client = TestClient(wazzup_app)
    event_id = client.post(
        "/mock/wazzup/events", json={"channel": "telegram", "chat_id": "c1", "text": "x"}
    ).json()["event"]["event_id"]
    client.post(
        "/mock/wazzup/messages",
        json={"channel": "telegram", "chat_id": "c1", "text": "msg"},
    )
    client.post("/mock/wazzup/faults", json={"fail_next_outbound": 3, "status_code": 503})

    reset = client.post("/mock/wazzup/reset")
    assert reset.status_code == 200
    assert client.get("/mock/wazzup/events").json()["events"] == []
    assert client.get("/mock/wazzup/messages").json()["messages"] == []
    assert client.get("/mock/wazzup/faults").json() == {
        "fail_next_outbound": 0,
        "status_code": 503,
    }
    assert client.get(f"/mock/wazzup/events/{event_id}").status_code == 404


# ===== Mock Bitrix24 =====


@pytest.fixture()
def bitrix_app(tmp_path, monkeypatch):
    token = "test-bitrix-token"
    monkeypatch.setenv("BITRIX_WEBHOOK_TOKEN", token)
    app = bitrix_main.create_app(db_path=str(tmp_path / "bitrix24.sqlite3"))
    app.state.test_token = token  # type: ignore[attr-defined]
    return app


@pytest.fixture()
def bitrix_client(bitrix_app):
    with TestClient(bitrix_app) as client:
        yield client


def _bpost(
    client: TestClient, method: str, body: dict | None = None, token: str = "test-bitrix-token"
):
    params = {"auth": token} if token else None
    return client.post(f"/rest/{method}", params=params, json=body or {})


def _task_payload(**overrides) -> dict:
    payload = {
        "TITLE": "Тестовая задача",
        "RESPONSIBLE_ID": 101,
        "CREATED_BY": 900,
        "DESCRIPTION": "Проверка мока",
    }
    payload.update(overrides)
    return payload


def test_bitrix_health(bitrix_client) -> None:
    response = bitrix_client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "mock-bitrix24"}


def test_bitrix_auth_and_unknown_method(bitrix_client) -> None:
    no_token = bitrix_client.post("/rest/tasks.task.add", json=_task_payload())
    assert no_token.status_code == 401
    assert no_token.json()["error"] == "INVALID_TOKEN"
    assert "error_description" in no_token.json()

    bad_token = _bpost(bitrix_client, "tasks.task.add", _task_payload(), token="wrong")
    assert bad_token.status_code == 401
    assert bad_token.json()["error"] == "INVALID_TOKEN"

    unknown = _bpost(bitrix_client, "unknown.method", {})
    assert unknown.status_code == 404
    assert unknown.json()["error"] == "METHOD_NOT_FOUND"

    header_auth = bitrix_client.post(
        "/rest/user.get",
        headers={"X-Bitrix-Token": "test-bitrix-token"},
        json={"ID": 101},
    )
    assert header_auth.status_code == 200
    assert header_auth.json()["result"]["id"] == 101


def test_bitrix_task_add_validation_and_fields(bitrix_client) -> None:
    assert _bpost(bitrix_client, "tasks.task.add", _task_payload(TITLE="")).status_code == 400
    assert (
        _bpost(bitrix_client, "tasks.task.add", _task_payload(DESCRIPTION=" ")).status_code == 400
    )
    missing_resp = _task_payload()
    missing_resp.pop("RESPONSIBLE_ID")
    assert _bpost(bitrix_client, "tasks.task.add", missing_resp).status_code == 400
    unknown_user = _bpost(bitrix_client, "tasks.task.add", _task_payload(RESPONSIBLE_ID=99999))
    assert unknown_user.status_code == 400
    assert unknown_user.json()["error"] == "USER_NOT_FOUND"
    assert _bpost(bitrix_client, "tasks.task.add", _task_payload(PRIORITY=3)).status_code == 400
    assert _bpost(bitrix_client, "tasks.task.add", _task_payload(STATUS=1)).status_code == 400

    created = _bpost(
        bitrix_client,
        "tasks.task.add",
        _task_payload(
            TAGS="a, b",
            UF_CRM_TASK=["CO_1"],
            UF_AI_CASE_ID="case-1",
            EXTRA_FIELD="extra",
            PRIORITY=2,
            STATUS=3,
            DEADLINE="2026-02-01T10:00:00Z",
        ),
    )
    assert created.status_code == 200
    body = created.json()
    assert set(body["time"]) == {"start", "finish", "duration", "processing"}
    task = body["result"]["task"]
    assert task["id"] == 1000
    assert task["title"] == "Тестовая задача"
    assert task["description"] == "Проверка мока"
    assert task["responsibleId"] == 101
    assert task["createdBy"] == 900
    assert task["deadline"] == "2026-02-01T10:00:00Z"
    assert task["priority"] == 2
    assert task["status"] == 3
    assert task["tags"] == ["a", "b"]
    assert task["ufCrmTask"] == ["CO_1"]
    assert task["ufFields"] == {"UF_AI_CASE_ID": "case-1", "EXTRA_FIELD": "extra"}
    assert task["createdAt"]
    assert task["updatedAt"]

    minimal = _bpost(bitrix_client, "tasks.task.add", _task_payload())
    minimal_task = minimal.json()["result"]["task"]
    assert minimal_task["id"] == 1001
    assert minimal_task["deadline"] is None
    assert minimal_task["priority"] == 1
    assert minimal_task["status"] == 2
    assert minimal_task["tags"] == []
    assert minimal_task["ufCrmTask"] == []
    assert minimal_task["ufFields"] == {}


def test_bitrix_task_get_update_list(bitrix_client) -> None:
    first = _bpost(bitrix_client, "tasks.task.add", _task_payload()).json()["result"]["task"]
    second = _bpost(
        bitrix_client,
        "tasks.task.add",
        _task_payload(RESPONSIBLE_ID=102, TAGS=["tag1", "tag2"], UF_AI_CASE_ID="case-1"),
    ).json()["result"]["task"]
    third = _bpost(
        bitrix_client,
        "tasks.task.add",
        _task_payload(CREATED_BY=901, UF_AI_CASE_ID="case-2"),
    ).json()["result"]["task"]

    got = _bpost(bitrix_client, "tasks.task.get", {"id": first["id"]})
    assert got.status_code == 200
    assert got.json()["result"]["task"]["id"] == first["id"]
    got_get = bitrix_client.get(
        "/rest/tasks.task.get",
        params={"auth": "test-bitrix-token", "id": first["id"]},
    )
    assert got_get.status_code == 200
    assert got_get.json()["result"]["task"]["id"] == first["id"]
    missing = _bpost(bitrix_client, "tasks.task.get", {"id": 99999})
    assert missing.status_code == 404
    assert missing.json()["error"] == "TASK_NOT_FOUND"

    updated = _bpost(
        bitrix_client,
        "tasks.task.update",
        {
            "id": first["id"],
            "TITLE": "Обновлённая задача",
            "RESPONSIBLE_ID": 102,
            "STATUS": 4,
            "TAGS": ["x"],
            "UF_AI_CASE_ID": "case-updated",
        },
    )
    assert updated.status_code == 200
    updated_task = updated.json()["result"]["task"]
    assert updated_task["title"] == "Обновлённая задача"
    assert updated_task["responsibleId"] == 102
    assert updated_task["status"] == 4
    assert updated_task["tags"] == ["x"]
    assert updated_task["ufFields"]["UF_AI_CASE_ID"] == "case-updated"
    assert updated_task["updatedAt"]

    assert (
        _bpost(bitrix_client, "tasks.task.update", {"id": 99999, "TITLE": "x"}).status_code == 404
    )
    bad_user_update = _bpost(
        bitrix_client, "tasks.task.update", {"id": first["id"], "RESPONSIBLE_ID": 99999}
    )
    assert bad_user_update.status_code == 400
    assert bad_user_update.json()["error"] == "USER_NOT_FOUND"

    by_responsible = _bpost(bitrix_client, "tasks.task.list", {"RESPONSIBLE_ID": 102})
    ids = [task["id"] for task in by_responsible.json()["result"]["tasks"]]
    assert first["id"] in ids
    assert second["id"] in ids
    assert third["id"] not in ids

    by_uf = _bpost(bitrix_client, "tasks.task.list", {"UF_AI_CASE_ID": "case-1"})
    ids = [task["id"] for task in by_uf.json()["result"]["tasks"]]
    assert second["id"] in ids
    assert first["id"] not in ids

    by_tag = _bpost(bitrix_client, "tasks.task.list", {"TAGS": "tag2"})
    assert [task["id"] for task in by_tag.json()["result"]["tasks"]] == [second["id"]]

    by_crm = _bpost(bitrix_client, "tasks.task.list", {"UF_CRM_TASK": "CO_1"})
    assert by_crm.json()["result"]["tasks"] == []

    limited = _bpost(bitrix_client, "tasks.task.list", {"limit": 1, "offset": 1})
    assert len(limited.json()["result"]["tasks"]) == 1
    assert limited.json()["result"]["tasks"][0]["id"] == second["id"]

    ordered = _bpost(bitrix_client, "tasks.task.list", {"order": {"ID": "desc"}})
    assert [task["id"] for task in ordered.json()["result"]["tasks"]] == [
        third["id"],
        second["id"],
        first["id"],
    ]

    via_get = bitrix_client.get(
        "/rest/tasks.task.list",
        params={"auth": "test-bitrix-token", "RESPONSIBLE_ID": "102", "limit": "10"},
    )
    assert via_get.status_code == 200
    assert len(via_get.json()["result"]["tasks"]) == 2


def test_bitrix_comments(bitrix_client) -> None:
    task = _bpost(bitrix_client, "tasks.task.add", _task_payload()).json()["result"]["task"]
    task_id = task["id"]

    first = _bpost(
        bitrix_client,
        "task.commentitem.add",
        {"TASKID": task_id, "FIELDS": {"POST_MESSAGE": "Комментарий", "AUTHOR_ID": 900}},
    )
    assert first.status_code == 200
    assert first.json()["result"] == 1

    second = _bpost(
        bitrix_client,
        "task.commentitem.add",
        {"TASKID": task_id, "FIELDS": {"POST_MESSAGE": "Второй", "AUTHOR_ID": 101}},
    )
    assert second.json()["result"] == 2

    listing = _bpost(bitrix_client, "task.commentitem.getlist", {"TASKID": task_id})
    assert listing.status_code == 200
    comments = listing.json()["result"]
    assert [comment["id"] for comment in comments] == [1, 2]
    assert comments[0]["taskId"] == task_id
    assert comments[0]["authorId"] == 900
    assert comments[0]["postMessage"] == "Комментарий"
    assert comments[0]["createdAt"]

    unknown_author = _bpost(
        bitrix_client,
        "task.commentitem.add",
        {"TASKID": task_id, "FIELDS": {"POST_MESSAGE": "x", "AUTHOR_ID": 99999}},
    )
    assert unknown_author.status_code == 400
    assert unknown_author.json()["error"] == "USER_NOT_FOUND"

    missing_task = _bpost(
        bitrix_client,
        "task.commentitem.add",
        {"TASKID": 99999, "FIELDS": {"POST_MESSAGE": "x", "AUTHOR_ID": 900}},
    )
    assert missing_task.status_code == 404
    assert missing_task.json()["error"] == "TASK_NOT_FOUND"
    assert _bpost(bitrix_client, "task.commentitem.getlist", {"TASKID": 99999}).status_code == 404
    assert (
        _bpost(
            bitrix_client,
            "task.commentitem.add",
            {"TASKID": task_id, "FIELDS": {"POST_MESSAGE": "", "AUTHOR_ID": 900}},
        ).status_code
        == 400
    )


def test_bitrix_users_and_companies(bitrix_client) -> None:
    user = _bpost(bitrix_client, "user.get", {"ID": 101})
    assert user.status_code == 200
    user_result = user.json()["result"]
    assert user_result["id"] == 101
    assert user_result["name"] == "Специалист по реализации"
    assert user_result["email"] is None
    assert user_result["active"] is True

    users = _bpost(bitrix_client, "user.get", {})
    assert users.status_code == 200
    users_result = users.json()["result"]
    assert len(users_result) == 5
    assert {item["id"] for item in users_result} == {900, 901, 101, 102, 103}

    missing = _bpost(bitrix_client, "user.get", {"ID": 99999})
    assert missing.status_code == 404
    assert missing.json()["error"] == "USER_NOT_FOUND"

    companies = _bpost(bitrix_client, "crm.company.list", {})
    assert companies.status_code == 200
    assert companies.json()["result"] == [
        {"ID": "1", "TITLE": "ООО Ромашка"},
        {"ID": "2", "TITLE": "ООО Лютик"},
    ]


def test_bitrix_fault_injection_and_reset(bitrix_app, bitrix_client) -> None:
    fault = bitrix_client.post(
        "/mock/bitrix24/faults",
        json={"fail_next": 1, "method": "tasks.task.add", "status_code": 503},
    )
    assert fault.status_code == 200
    assert bitrix_client.get("/mock/bitrix24/faults").json()["faults"][0]["fail_next"] == 1

    first = _bpost(bitrix_client, "tasks.task.add", _task_payload())
    assert first.status_code == 503
    first_body = first.json()
    assert first_body["error"] == "INJECTED_FAILURE"
    assert first_body["error_description"] == "Injected fault for tasks.task.add"
    assert set(first_body["time"]) == {"start", "finish", "duration", "processing"}
    assert bitrix_client.get("/mock/bitrix24/tasks").json()["tasks"] == []

    second = _bpost(bitrix_client, "tasks.task.add", _task_payload())
    assert second.status_code == 200
    assert second.json()["result"]["task"]["id"] == 1000
    assert bitrix_client.get("/mock/bitrix24/faults").json()["faults"] == []

    # Сбой с method=null не расходуется на неизвестный метод (проверка method раньше).
    bitrix_client.post(
        "/mock/bitrix24/faults", json={"fail_next": 1, "method": None, "status_code": 500}
    )
    assert _bpost(bitrix_client, "unknown.method", {}).status_code == 404
    assert _bpost(bitrix_client, "user.get", {"ID": 101}).status_code == 500
    assert _bpost(bitrix_client, "user.get", {"ID": 101}).status_code == 200

    task_id = second.json()["result"]["task"]["id"]
    _bpost(
        bitrix_client,
        "task.commentitem.add",
        {"TASKID": task_id, "FIELDS": {"POST_MESSAGE": "Комментарий", "AUTHOR_ID": 900}},
    )
    bitrix_client.post(
        "/mock/bitrix24/faults", json={"fail_next": 5, "method": None, "status_code": 503}
    )

    reset = bitrix_client.post("/mock/bitrix24/reset")
    assert reset.status_code == 200
    state = bitrix_client.get("/mock/bitrix24/state").json()
    assert state["tasks"] == []
    assert state["comments"] == []
    assert state["faults"] == []
    assert len(state["users"]) == 5
    assert state["companies"] == [
        {"ID": "1", "TITLE": "ООО Ромашка"},
        {"ID": "2", "TITLE": "ООО Лютик"},
    ]
    created_after_reset = _bpost(bitrix_client, "tasks.task.add", _task_payload())
    assert created_after_reset.status_code == 200
    assert created_after_reset.json()["result"]["task"]["id"] == 1000


def test_bitrix_state_endpoints(bitrix_client) -> None:
    task = _bpost(bitrix_client, "tasks.task.add", _task_payload()).json()["result"]["task"]
    _bpost(
        bitrix_client,
        "task.commentitem.add",
        {"TASKID": task["id"], "FIELDS": {"POST_MESSAGE": "Коммент", "AUTHOR_ID": 900}},
    )
    tasks = bitrix_client.get("/mock/bitrix24/tasks").json()["tasks"]
    assert len(tasks) == 1
    comments = bitrix_client.get("/mock/bitrix24/comments").json()["comments"]
    assert len(comments) == 1
    assert comments[0]["postMessage"] == "Коммент"
