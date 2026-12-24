"""Мок Битрикс24 REST API: задачи, комментарии, пользователи, компании (SQLite)."""

from __future__ import annotations

import hmac
import json
import os
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from mocks.bitrix24.storage import BitrixStorage

METHODS = {
    "tasks.task.add": "task_add",
    "tasks.task.update": "task_update",
    "tasks.task.get": "task_get",
    "tasks.task.list": "task_list",
    "task.commentitem.add": "comment_add",
    "task.commentitem.getlist": "comment_list",
    "user.get": "user_get",
    "crm.company.list": "company_list",
}

STANDARD_TASK_FIELDS = {
    "TITLE",
    "DESCRIPTION",
    "RESPONSIBLE_ID",
    "CREATED_BY",
    "DEADLINE",
    "PRIORITY",
    "STATUS",
    "TAGS",
    "UF_CRM_TASK",
}


class BitrixError(Exception):
    def __init__(self, status_code: int, code: str, description: str) -> None:
        super().__init__(description)
        self.status_code = status_code
        self.code = code
        self.description = description


class FaultInput(BaseModel):
    fail_next: int = Field(ge=0)
    method: str | None = None
    status_code: int = Field(default=503, ge=400, le=599)


def _time_info(start: float) -> dict[str, float]:
    finish = time.perf_counter()
    duration = finish - start
    return {
        "start": start,
        "finish": finish,
        "duration": duration,
        "processing": duration,
    }


def _success(result: Any, start: float) -> JSONResponse:
    return JSONResponse(
        status_code=200,
        content={"result": result, "time": _time_info(start)},
    )


def _error(
    status_code: int, code: str, description: str, start: float | None = None
) -> JSONResponse:
    content: dict[str, Any] = {"error": code, "error_description": description}
    if start is not None:
        content["time"] = _time_info(start)
    return JSONResponse(status_code=status_code, content=content)


def _parse_int(value: Any, field: str, *, code: str = "INVALID_ARGUMENT") -> int:
    if isinstance(value, bool):
        raise BitrixError(400, code, f"{field} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise BitrixError(400, code, f"{field} must be an integer") from exc


def _require_non_empty_str(fields: dict[str, Any], key: str) -> str:
    value = fields.get(key)
    if not isinstance(value, str) or not value.strip():
        raise BitrixError(400, "INVALID_ARGUMENT", f"{key} is required and must be non-empty")
    return value


def _normalize_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, list):
        return [str(item) for item in value]
    raise BitrixError(400, "INVALID_ARGUMENT", "TAGS must be a list or string")


def _normalize_uf_crm_task(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    if isinstance(value, str):
        return [value] if value.strip() else []
    raise BitrixError(400, "INVALID_ARGUMENT", "UF_CRM_TASK must be a list")


def _validate_deadline(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    raise BitrixError(400, "INVALID_ARGUMENT", "DEADLINE must be a string or null")


def _validate_priority(value: Any, default: int | None = 1) -> int:
    if value is None and default is not None:
        return default
    priority = _parse_int(value, "PRIORITY")
    if priority not in (0, 1, 2):
        raise BitrixError(400, "INVALID_ARGUMENT", "PRIORITY must be 0, 1 or 2")
    return priority


def _validate_status(value: Any, default: int | None = 2) -> int:
    if value is None and default is not None:
        return default
    status = _parse_int(value, "STATUS")
    if status < 2 or status > 6:
        raise BitrixError(400, "INVALID_ARGUMENT", "STATUS must be between 2 and 6")
    return status


def create_app(db_path: str | None = None) -> FastAPI:
    storage_path = db_path or os.getenv("MOCK_BITRIX24_DB", "/data/bitrix24.sqlite3")
    token = os.getenv("BITRIX_WEBHOOK_TOKEN", "dev-bitrix-token")
    storage = BitrixStorage(storage_path)

    app = FastAPI(
        title="Mock Bitrix24 API",
        version="0.2.0",
        description=(
            "Мок Битрикс24: задачи, комментарии, пользователи, CRM-компании и fault injection."
        ),
    )
    app.state.storage = storage

    def _require_user(storage_: BitrixStorage, value: Any, field: str) -> int:
        user_id = _parse_int(value, field, code="USER_NOT_FOUND")
        if not storage_.user_exists(user_id):
            raise BitrixError(400, "USER_NOT_FOUND", f"User {user_id} not found")
        return user_id

    def _require_user_field(fields: dict[str, Any], key: str) -> int:
        if key not in fields or fields[key] in (None, ""):
            raise BitrixError(400, "INVALID_ARGUMENT", f"{key} is required")
        return _require_user(storage, fields[key], key)

    def _task_add(fields: dict[str, Any]) -> dict[str, Any]:
        title = _require_non_empty_str(fields, "TITLE")
        description = _require_non_empty_str(fields, "DESCRIPTION")
        responsible_id = _require_user_field(fields, "RESPONSIBLE_ID")
        created_by = _require_user_field(fields, "CREATED_BY")
        priority = _validate_priority(fields.get("PRIORITY"))
        status = _validate_status(fields.get("STATUS"))
        tags = _normalize_tags(fields.get("TAGS"))
        uf_crm_task = _normalize_uf_crm_task(fields.get("UF_CRM_TASK"))
        deadline = _validate_deadline(fields.get("DEADLINE"))
        extra_fields = {
            key: value for key, value in fields.items() if key not in STANDARD_TASK_FIELDS
        }
        task = storage.create_task(
            {
                "title": title,
                "description": description,
                "responsible_id": responsible_id,
                "created_by": created_by,
                "deadline": deadline,
                "priority": priority,
                "status": status,
                "tags": tags,
                "uf_crm_task": uf_crm_task,
                "uf_fields": extra_fields,
            }
        )
        return {"task": task}

    def _task_id_from_fields(fields: dict[str, Any]) -> int:
        value = fields.get("id", fields.get("ID"))
        if value is None or value == "":
            raise BitrixError(400, "INVALID_ARGUMENT", "id is required")
        return _parse_int(value, "id")

    def _task_update(fields: dict[str, Any]) -> dict[str, Any]:
        task_id = _task_id_from_fields(fields)
        existing = storage.get_task(task_id)
        if existing is None:
            raise BitrixError(404, "TASK_NOT_FOUND", f"Task {task_id} not found")
        data: dict[str, Any] = {
            "title": existing["title"],
            "description": existing["description"],
            "responsible_id": existing["responsibleId"],
            "created_by": existing["createdBy"],
            "deadline": existing["deadline"],
            "priority": existing["priority"],
            "status": existing["status"],
            "tags": list(existing["tags"]),
            "uf_crm_task": list(existing["ufCrmTask"]),
            "uf_fields": dict(existing["ufFields"]),
        }
        if "TITLE" in fields:
            data["title"] = _require_non_empty_str(fields, "TITLE")
        if "DESCRIPTION" in fields:
            data["description"] = _require_non_empty_str(fields, "DESCRIPTION")
        if "RESPONSIBLE_ID" in fields:
            data["responsible_id"] = _require_user_field(fields, "RESPONSIBLE_ID")
        if "CREATED_BY" in fields:
            data["created_by"] = _require_user_field(fields, "CREATED_BY")
        if "DEADLINE" in fields:
            data["deadline"] = _validate_deadline(fields.get("DEADLINE"))
        if "PRIORITY" in fields:
            data["priority"] = _validate_priority(fields.get("PRIORITY"), default=None)
        if "STATUS" in fields:
            data["status"] = _validate_status(fields.get("STATUS"), default=None)
        if "TAGS" in fields:
            data["tags"] = _normalize_tags(fields.get("TAGS"))
        if "UF_CRM_TASK" in fields:
            data["uf_crm_task"] = _normalize_uf_crm_task(fields.get("UF_CRM_TASK"))
        for key, value in fields.items():
            if key in STANDARD_TASK_FIELDS or key in ("id", "ID"):
                continue
            data["uf_fields"][key] = value
        updated = storage.update_task(task_id, data)
        return {"task": updated}

    def _task_get(fields: dict[str, Any]) -> dict[str, Any]:
        task_id = _task_id_from_fields(fields)
        task = storage.get_task(task_id)
        if task is None:
            raise BitrixError(404, "TASK_NOT_FOUND", f"Task {task_id} not found")
        return {"task": task}

    def _value_list(value: Any) -> list[Any]:
        if isinstance(value, list):
            return value
        if isinstance(value, str) and "," in value:
            return [part.strip() for part in value.split(",") if part.strip()]
        return [value]

    def _int_values(value: Any) -> list[int]:
        try:
            return [int(item) for item in _value_list(value)]
        except (TypeError, ValueError) as exc:
            raise BitrixError(400, "INVALID_ARGUMENT", "Invalid numeric filter value") from exc

    def _task_list(fields: dict[str, Any]) -> dict[str, Any]:
        working = dict(fields)
        filter_value = working.pop("filter", None)
        if isinstance(filter_value, str):
            try:
                filter_value = json.loads(filter_value)
            except json.JSONDecodeError:
                filter_value = None
        if isinstance(filter_value, dict):
            working.update(filter_value)
        tasks = storage.list_tasks()
        filtered = []
        for task in tasks:
            matches = True
            if "RESPONSIBLE_ID" in working:
                matches = matches and task["responsibleId"] in _int_values(
                    working["RESPONSIBLE_ID"]
                )
            if "CREATED_BY" in working:
                matches = matches and task["createdBy"] in _int_values(working["CREATED_BY"])
            if "STATUS" in working:
                matches = matches and task["status"] in _int_values(working["STATUS"])
            if "TAG" in working or "TAGS" in working:
                raw_tags = working.get("TAG", working.get("TAGS"))
                wanted = [str(v) for v in _value_list(raw_tags)]
                matches = matches and any(tag in task["tags"] for tag in wanted)
            if "UF_CRM_TASK" in working:
                wanted = [str(v) for v in _value_list(working["UF_CRM_TASK"])]
                existing = [str(v) for v in task["ufCrmTask"]]
                matches = matches and any(item in existing for item in wanted)
            for key, value in working.items():
                if not key.startswith("UF_") or key == "UF_CRM_TASK":
                    continue
                field_value = task["ufFields"].get(key)
                wanted = [str(v) for v in _value_list(value)]
                matches = matches and field_value is not None and str(field_value) in wanted
            if matches:
                filtered.append(task)

        order = working.get("order")
        if isinstance(order, str):
            try:
                order = json.loads(order)
            except json.JSONDecodeError:
                order = None
        if isinstance(order, dict) and order:
            order_map = {
                "id": "id",
                "ID": "id",
                "responsible_id": "responsibleId",
                "RESPONSIBLE_ID": "responsibleId",
                "created_by": "createdBy",
                "CREATED_BY": "createdBy",
                "status": "status",
                "STATUS": "status",
                "priority": "priority",
                "PRIORITY": "priority",
                "deadline": "deadline",
                "DEADLINE": "deadline",
                "created_at": "createdAt",
                "CREATED_AT": "createdAt",
                "updated_at": "updatedAt",
                "UPDATED_AT": "updatedAt",
            }
            for raw_key, direction in reversed(list(order.items())):
                key = order_map.get(raw_key) or order_map.get(str(raw_key).lower())
                if key is None:
                    continue
                reverse = str(direction).lower() == "desc"
                filtered.sort(
                    key=lambda item, k=key: (item.get(k) is None, item.get(k)),
                    reverse=reverse,
                )

        limit = working.get("limit", 50)
        offset = working.get("offset", 0)
        try:
            limit_int = int(limit)
        except (TypeError, ValueError):
            limit_int = 50
        try:
            offset_int = int(offset)
        except (TypeError, ValueError):
            offset_int = 0
        limit_int = max(0, min(limit_int, 100))
        offset_int = max(0, offset_int)
        return {"tasks": filtered[offset_int : offset_int + limit_int]}

    def _comment_add(fields: dict[str, Any]) -> int:
        if "TASKID" not in fields or fields["TASKID"] in (None, ""):
            raise BitrixError(400, "INVALID_ARGUMENT", "TASKID is required")
        task_id = _parse_int(fields["TASKID"], "TASKID")
        comment_fields = fields.get("FIELDS")
        if not isinstance(comment_fields, dict):
            raise BitrixError(400, "INVALID_ARGUMENT", "FIELDS must be an object")
        post_message = comment_fields.get("POST_MESSAGE")
        if not isinstance(post_message, str) or not post_message.strip():
            raise BitrixError(400, "INVALID_ARGUMENT", "POST_MESSAGE is required and non-empty")
        if storage.get_task(task_id) is None:
            raise BitrixError(404, "TASK_NOT_FOUND", f"Task {task_id} not found")
        if "AUTHOR_ID" not in comment_fields or comment_fields["AUTHOR_ID"] in (None, ""):
            raise BitrixError(400, "INVALID_ARGUMENT", "AUTHOR_ID is required")
        author_id = _require_user(storage, comment_fields["AUTHOR_ID"], "AUTHOR_ID")
        return storage.add_comment(task_id, author_id, post_message)

    def _comment_list(fields: dict[str, Any]) -> list[dict[str, Any]]:
        if "TASKID" not in fields or fields["TASKID"] in (None, ""):
            raise BitrixError(400, "INVALID_ARGUMENT", "TASKID is required")
        task_id = _parse_int(fields["TASKID"], "TASKID")
        if storage.get_task(task_id) is None:
            raise BitrixError(404, "TASK_NOT_FOUND", f"Task {task_id} not found")
        return storage.list_comments(task_id)

    def _user_get(fields: dict[str, Any]) -> Any:
        if "ID" in fields and str(fields["ID"]).strip() != "":
            user_id = _parse_int(fields["ID"], "ID", code="USER_NOT_FOUND")
            user = storage.get_user(user_id)
            if user is None:
                raise BitrixError(404, "USER_NOT_FOUND", f"User {user_id} not found")
            return user
        return storage.list_users()

    def _company_list(fields: dict[str, Any]) -> list[dict[str, str]]:
        return storage.list_companies()

    handlers = {
        "tasks.task.add": _task_add,
        "tasks.task.update": _task_update,
        "tasks.task.get": _task_get,
        "tasks.task.list": _task_list,
        "task.commentitem.add": _comment_add,
        "task.commentitem.getlist": _comment_list,
        "user.get": _user_get,
        "crm.company.list": _company_list,
    }

    async def _read_fields(request: Request) -> dict[str, Any]:
        if request.method == "POST":
            raw = await request.body()
            if not raw.strip():
                return {}
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise BitrixError(400, "INVALID_ARGUMENT", "Invalid JSON body") from exc
            if not isinstance(data, dict):
                raise BitrixError(400, "INVALID_ARGUMENT", "JSON body must be an object")
            return data
        return {key: value for key, value in request.query_params.items() if key != "auth"}

    async def _dispatch(method: str, request: Request) -> JSONResponse:
        start = time.perf_counter()
        query_auth = request.query_params.get("auth")
        header_auth = request.headers.get("X-Bitrix-Token")
        candidates = [value for value in (query_auth, header_auth) if value]
        if not any(hmac.compare_digest(value, token) for value in candidates):
            return _error(401, "INVALID_TOKEN", "Invalid or missing auth token")
        if method not in METHODS:
            return _error(404, "METHOD_NOT_FOUND", f"Unknown method: {method}")
        fault_status = storage.consume_fault(method)
        if fault_status is not None:
            return _error(
                fault_status,
                "INJECTED_FAILURE",
                f"Injected fault for {method}",
                start=start,
            )
        try:
            fields = await _read_fields(request)
            result = handlers[method](fields)
        except BitrixError as exc:
            return _error(exc.status_code, exc.code, exc.description)
        return _success(result, start)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "mock-bitrix24"}

    @app.post("/rest/{method}")
    async def rest_post(method: str, request: Request) -> JSONResponse:
        return await _dispatch(method, request)

    @app.get("/rest/{method}")
    async def rest_get(method: str, request: Request) -> JSONResponse:
        return await _dispatch(method, request)

    @app.get("/mock/bitrix24/state")
    def state() -> dict[str, Any]:
        tasks = storage.list_tasks()
        comments: list[dict[str, Any]] = []
        for task in tasks:
            comments.extend(storage.list_comments(task["id"]))
        return {
            "users": storage.list_users(),
            "companies": storage.list_companies(),
            "tasks": tasks,
            "comments": comments,
            "faults": storage.list_faults(),
        }

    @app.get("/mock/bitrix24/tasks")
    def list_state_tasks() -> dict[str, Any]:
        return {"tasks": storage.list_tasks()}

    @app.get("/mock/bitrix24/comments")
    def list_state_comments() -> dict[str, Any]:
        comments: list[dict[str, Any]] = []
        for task in storage.list_tasks():
            comments.extend(storage.list_comments(task["id"]))
        return {"comments": comments}

    @app.post("/mock/bitrix24/faults")
    def set_faults(payload: FaultInput) -> dict[str, Any]:
        storage.add_fault(
            method=payload.method,
            fail_next=payload.fail_next,
            status_code=payload.status_code,
        )
        return {"status": "ok", "faults": storage.list_faults()}

    @app.get("/mock/bitrix24/faults")
    def get_faults() -> dict[str, Any]:
        return {"faults": storage.list_faults()}

    @app.post("/mock/bitrix24/reset")
    def reset() -> dict[str, str]:
        storage.reset()
        return {"status": "reset"}

    return app


app = create_app()
