"""Authenticated MCP tools for operating the primary admin panel."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Literal

import httpx
from fastapi import FastAPI
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.routing import BaseRoute, Match, Mount
from starlette.types import Receive, Scope, Send
from starlette._utils import get_route_path


log = logging.getLogger(__name__)
_SECRET_KEYS = {
    "activation_url", "drive_link", "drive_file_id", "limited_link", "happ_install_code",
    "token_nonce", "token_hash", "browser_hash", "device_hash", "encrypted_link",
}
_MAX_MCP_IDS = 500


class _ExactPathASGIRoute(BaseRoute):
    """Dispatch the MCP app at the mount prefix with or without a trailing slash."""

    def __init__(self, path: str, child_app):
        self.path = path.rstrip("/")
        self.child_app = child_app

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if scope["type"] != "http" or get_route_path(scope) != self.path:
            return Match.NONE, {}
        root_path = scope.get("root_path", "")
        path = scope["path"].rstrip("/") + "/"
        return Match.FULL, {
            "path": path,
            "raw_path": path.encode("ascii"),
            "root_path": root_path + self.path,
            "endpoint": self.child_app,
        }

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.child_app(scope, receive, send)

    def url_path_for(self, name: str, /, **path_params: Any):
        if name == "mcp-agent-exact" and not path_params:
            from starlette.datastructures import URLPath

            return URLPath(self.path, name=name)
        from starlette.routing import NoMatchFound

        raise NoMatchFound(name, path_params)


def _public(value: Any) -> Any:
    """Remove bearer links and internal identifiers from ordinary tool results."""
    if isinstance(value, dict):
        return {key: _public(item) for key, item in value.items() if key not in _SECRET_KEYS}
    if isinstance(value, list):
        return [_public(item) for item in value]
    return value


def _subscription_status(user: dict[str, Any]) -> dict[str, Any]:
    """Expose effective access status separately from the panel's stored toggle."""
    result = dict(user)
    lifecycle_status = result.get("status")
    configured_enabled = result.get("enabled") is True
    expires_at = result.get("expires_at")
    expired = False
    expiry_valid = True
    if expires_at is not None:
        try:
            parsed_expiry = (expires_at if isinstance(expires_at, datetime)
                             else datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")))
            if parsed_expiry.tzinfo is None:
                parsed_expiry = parsed_expiry.replace(tzinfo=timezone.utc)
            expired = parsed_expiry <= datetime.now(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            expiry_valid = False

    if lifecycle_status == "pending_delete":
        status = "pending_delete"
    elif lifecycle_status != "active":
        status = str(lifecycle_status or "inactive")
    elif not configured_enabled:
        status = "disabled"
    elif not expiry_valid:
        status = "unknown"
    elif expired:
        status = "expired"
    else:
        status = "active"

    is_active = status == "active"
    result["lifecycle_status"] = lifecycle_status
    result["user_id"] = result.get("id")
    result["configured_enabled"] = configured_enabled
    result["enabled"] = is_active
    result["is_active"] = is_active
    result["status"] = status
    return _public(result)


def _public_subscription_result(value: Any) -> Any:
    """Sanitize an API result and normalize a subscription nested under `user`."""
    result = _public(value)
    if isinstance(result, dict) and isinstance(result.get("user"), dict):
        result["user"] = _subscription_status(result["user"])
    return result


def install(app: FastAPI, panel) -> bool:
    """Mount the MCP endpoint when a valid 64-hex secret is configured."""
    secret = os.getenv("MCP_HASH", "").strip() or os.getenv("mcp_hash", "").strip()
    if not secret:
        log.info("MCP admin endpoint is disabled (mcp_hash is not configured)")
        return False
    if not re.fullmatch(r"[A-Fa-f0-9]{64}", secret):
        raise RuntimeError("mcp_hash must contain exactly 64 hexadecimal characters")

    mcp = MCPServer(
        name="zeva-admin",
        title="Zeva Admin",
        description="Управление основной админ-панелью Zeva Online.",
        instructions=(
            "Работай только с основной средой /admin. Для любых изменений используй инструменты панели. "
            "Для поиска подписки по шестисимвольному ID профиля используй find_subscription_by_public_id; "
            "он вернёт внутренний user_id, который передавай существующим инструментам управления подписками. "
            "Массовые изменения выполняй пакетными инструментами. Перед созданием, изменением, удалением, "
            "сбросом или синхронизацией передай confirm=true. После изменений показывай журнал через list_recent_events; "
            "отменяй событие только через undo_event с confirm=true. Секретные ссылки возвращай только по явному запросу."
        ),
        version="1.1.0",
    )
    # MCP tools call the local FastAPI admin routes in-process. Reuse one
    # ASGI client/connection pool instead of rebuilding the transport and
    # client for every tool invocation.
    admin_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://zeva-online.onrender.com",
        timeout=httpx.Timeout(60.0, connect=5.0),
    )

    async def admin_api(method: str, path: str, data: dict | None = None) -> Any:
        """Call an existing primary admin API route in-process using a short-lived signed session."""
        if not path.startswith("/api/admin/") or path.startswith("/api/admin/test"):
            raise ToolError("Только API основной админ-панели доступно через этот инструмент")
        username = os.getenv("ADMIN_USERNAME", "").strip()
        session_secret = os.getenv("SESSION_SECRET", "")
        if not username or len(session_secret) < 32:
            raise ToolError("Основная админ-панель не настроена")
        csrf = secrets.token_urlsafe(24)
        session = panel._sign_session({
            "u": username,
            "c": csrf,
            "environment": "main",
            "exp": int(time.time()) + 120,
        })
        try:
            response = await admin_client.request(
                method,
                path,
                json=data,
                cookies={"admin_session": session},
                headers={"x-csrf-token": csrf, "accept": "application/json"},
            )
        except httpx.TimeoutException as exc:
            raise ToolError(f"Панель не ответила вовремя ({type(exc).__name__}); проверь состояние операции отдельно.") from None
        content_type = response.headers.get("content-type", "")
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail", "")
            except Exception:
                detail = response.text[:500]
            safe_detail = panel._safe_sync_error(str(detail)) if detail else ""
            raise ToolError(f"Панель вернула HTTP {response.status_code}: {safe_detail}")
        if "application/json" in content_type:
            return response.json()
        return response.text

    @asynccontextmanager
    async def main_database():
        token = panel._test_environment.set(False)
        try:
            pool = await panel.state.db()
            if pool is None:
                raise ToolError("Основная база данных недоступна")
            yield pool
        finally:
            panel._test_environment.reset(token)

    async def require_confirm(confirm: bool) -> None:
        if confirm is not True:
            raise ToolError("Подтвердите действие параметром confirm=true")

    def safe_tool():
        """Keep tool failures actionable instead of returning an empty MCP error."""
        direct_journal_tools = {
            "bulk_update_subscriptions", "bulk_deactivate_subscriptions", "bulk_set_activation_limits",
            "set_subscription_visible_servers", "add_placeholder_server", "remove_placeholder_server",
        }
        journal_labels = {
            "create_subscription": "Создание подписки", "update_subscription": "Изменение подписки",
            "deactivate_subscription": "Отключение подписки", "bulk_update_subscriptions": "Массовое изменение подписок",
            "bulk_deactivate_subscriptions": "Массовое отключение подписок",
            "set_activation_limit": "Лимит Render-активации", "bulk_set_activation_limits": "Массовый лимит Render-активации",
            "update_server": "Изменение сервера", "bulk_update_servers": "Массовое изменение серверов",
            "bulk_rename_servers": "Переименование серверов", "bulk_set_server_visibility": "Видимость серверов",
            "set_subscription_visible_servers": "Серверы подписки", "bulk_update_subscription_servers": "Серверы подписки",
            "add_placeholder_server": "Добавление заглушки", "remove_placeholder_server": "Удаление заглушки",
            "set_maintenance_mode": "Режим технических работ", "update_settings": "Настройки панели",
            "refresh_server_sources": "Обновление каталога серверов", "clear_server_cache": "Перестроение каталога серверов",
        }
        def decorate(fn):
            @functools.wraps(fn)
            async def wrapped(*args, **kwargs):
                journal_action = f"MCP: {journal_labels.get(fn.__name__, fn.__name__)}"
                actor_token = panel._journal_actor.set("mcp")
                action_token = panel._journal_action.set(journal_action)
                before = None
                try:
                    if fn.__name__ in direct_journal_tools:
                        pool = await panel.state.db()
                        async with pool.acquire() as conn:
                            before = await panel._journal_snapshot(conn)
                    return await fn(*args, **kwargs)
                except ToolError:
                    raise
                except Exception as exc:
                    message = str(exc).strip()
                    safe_message = panel._safe_sync_error(message) if message else ""
                    log.error("MCP tool failed (tool=%s, error=%s)", fn.__name__, type(exc).__name__)
                    detail = f": {safe_message}" if safe_message else ""
                    raise ToolError(
                        f"Инструмент {fn.__name__} завершился с ошибкой ({type(exc).__name__}){detail}"
                    ) from None
                finally:
                    if before is not None:
                        try:
                            pool = await panel.state.db()
                            async with pool.acquire() as conn:
                                after = await panel._journal_snapshot(conn)
                                changes = panel._journal_diff(before, after)
                                if changes:
                                    async with conn.transaction():
                                        await panel._journal_store_changes(
                                            conn, changes, action=journal_action, source="mcp",
                                        )
                        except Exception as journal_error:
                            log.error("MCP journal write failed (tool=%s, error=%s)",
                                      fn.__name__, type(journal_error).__name__)
                    panel._journal_action.reset(action_token)
                    panel._journal_actor.reset(actor_token)
            return mcp.tool()(wrapped)
        return decorate

    def sync_path(path: str, sync_drive: bool) -> str:
        if not isinstance(sync_drive, bool):
            raise ToolError("sync_drive должен быть true или false")
        return path + ("&" if "?" in path else "?") + f"sync_drive={'true' if sync_drive else 'false'}"

    def page_args(limit: int, offset: int) -> tuple[int, int]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ToolError("limit должен быть целым числом от 1 до 500")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ToolError("offset должен быть неотрицательным целым числом")
        return limit, offset

    def server_edits(value: list[dict[str, Any]], *, global_edit: bool) -> list[dict[str, Any]]:
        if not isinstance(value, list) or not value or len(value) > 500:
            raise ToolError("Передай от 1 до 500 серверов")
        allowed = {"server_id", "custom_name", "hidden"}
        required = {"server_id"}
        if global_edit:
            allowed.add("sort_order")
            required.update({"hidden", "sort_order"})
        normalized = []
        seen = set()
        for index, item in enumerate(value, start=1):
            if not isinstance(item, dict):
                raise ToolError(f"Элемент servers[{index}] должен быть объектом")
            unknown = set(item) - allowed
            missing = required - set(item)
            if unknown:
                raise ToolError(f"servers[{index}]: неизвестные поля {', '.join(sorted(unknown))}; используй server_id, custom_name, hidden, sort_order")
            if missing:
                raise ToolError(f"servers[{index}]: не хватает полей {', '.join(sorted(missing))}")
            if not isinstance(item["server_id"], str) or not item["server_id"].strip():
                raise ToolError(f"servers[{index}].server_id должен быть непустой строкой")
            if len(item["server_id"]) > 200:
                raise ToolError(f"servers[{index}].server_id не должен превышать 200 символов")
            if item["server_id"] in seen:
                raise ToolError("В пакете есть повторяющиеся server_id")
            seen.add(item["server_id"])
            if "hidden" in item and item["hidden"] is not None and not isinstance(item["hidden"], bool):
                raise ToolError(f"servers[{index}].hidden должен быть true или false")
            if "custom_name" in item and item["custom_name"] is not None and not isinstance(item["custom_name"], str):
                raise ToolError(f"servers[{index}].custom_name должен быть строкой или null")
            if isinstance(item.get("custom_name"), str) and len(item["custom_name"]) > 200:
                raise ToolError(f"servers[{index}].custom_name не должен превышать 200 символов")
            if global_edit and (isinstance(item["sort_order"], bool) or not isinstance(item["sort_order"], int)):
                raise ToolError(f"servers[{index}].sort_order должен быть целым числом")
            if global_edit and not -100_000 <= item["sort_order"] <= 100_000:
                raise ToolError(f"servers[{index}].sort_order должен быть от -100000 до 100000")
            normalized.append(dict(item))
        return normalized

    async def direct_drive_sync(user_ids: list[int] | None, requested: bool) -> dict[str, Any]:
        if not isinstance(requested, bool):
            raise ToolError("sync_drive должен быть true или false")
        if not requested:
            return {"ok": True, "skipped": True, "message": "Синхронизация Drive не запрошена; вызови sync_drive_now после пакетных изменений."}
        return await panel.state.request_drive_sync(user_ids)

    async def server_page(
        *, fields: list[str] | None = None, limit: int = 50, offset: int = 0,
        search: str | None = None, source: str = "all",
    ) -> dict[str, Any]:
        limit, offset = page_args(limit, offset)
        if not isinstance(source, str) or source not in {"all", "primary", "sas"}:
            raise ToolError("source должен быть all, primary или sas")
        allowed = {"server_id", "name", "original_name", "custom_name", "hidden", "global_hidden",
                   "source", "sort_order", "provider_order", "present_upstream"}
        if fields is not None and (not isinstance(fields, list) or len(fields) > len(allowed)
                                   or any(not isinstance(field, str) for field in fields)):
            raise ToolError("fields должен быть списком имён полей сервера")
        if search is not None and (not isinstance(search, str) or len(search) > 200):
            raise ToolError("search должен быть строкой не длиннее 200 символов")
        requested = fields or ["server_id", "name", "source", "hidden", "sort_order"]
        if any(field not in allowed for field in requested):
            raise ToolError(f"Неизвестные поля сервера. Разрешены: {', '.join(sorted(allowed))}")
        selected = list(dict.fromkeys(["server_id", *requested]))
        clauses = ["present_upstream=TRUE"]
        params: list[Any] = []
        if source != "all":
            params.append(source)
            clauses.append(f"source=${len(params)}")
        if search and search.strip():
            params.append(search.strip().lower())
            clauses.append(f"(strpos(lower(original_name),${len(params)})>0 OR strpos(lower(COALESCE(custom_name,'')),${len(params)})>0 OR strpos(lower(id),${len(params)})>0)")
        where_sql = " AND ".join(clauses)
        order_sql = "CASE WHEN source='sas' THEN 1 ELSE 0 END,sort_order,id"
        async with main_database() as pool:
            async with pool.acquire() as conn:
                count = await conn.fetchval(f"SELECT count(*) FROM servers WHERE {where_sql}", *params)
                page_params = [*params, limit, offset]
                rows = await conn.fetch(
                    f"SELECT id,original_name,custom_name,hidden,source,sort_order,provider_order,present_upstream "
                    f"FROM servers WHERE {where_sql} ORDER BY {order_sql} "
                    f"LIMIT ${len(params)+1} OFFSET ${len(params)+2}", *page_params,
                )
        output = []
        for row in rows:
            values = dict(row)
            values["server_id"] = values.pop("id")
            values["name"] = values.get("custom_name") or values["original_name"]
            values["global_hidden"] = values["hidden"]
            output.append({key: values.get(key) for key in selected})
        return {"servers": output, "total": int(count or 0), "limit": limit, "offset": offset,
                "has_more": offset + len(output) < int(count or 0)}

    async def raw_subscription(user_id: int) -> dict | None:
        """Load one primary subscription without serializing the whole subscriber list."""
        async with main_database() as pool:
            async with pool.acquire() as conn:
                row = await conn.fetchrow("""SELECT u.*,
                    (a.user_id IS NOT NULL) AS activation_enabled,
                    a.token_nonce AS activation_nonce,a.activated_at AS activation_at,
                    a.device_limit AS activation_limit,
                    (SELECT count(*) FROM activation_devices d WHERE d.user_id=a.user_id) AS activation_devices_count,
                    (SELECT count(*) FROM activation_devices d WHERE d.user_id=a.user_id
                        AND d.encrypted_link IS NOT NULL) AS activation_links_count
                    FROM users u LEFT JOIN subscription_activation a ON a.user_id=u.id
                    WHERE u.id=$1""", user_id)
        if row is None:
            return None
        user = panel._serialize(row)
        nonce = user.pop("activation_nonce", None)
        user["activation_id"] = panel._main_activation_id(user_id) if user.get("activation_enabled") else None
        user["activation_url"] = (panel._main_activation_url(user_id, nonce)
                                  if user.get("activation_enabled") and nonce else None)
        return user

    async def subscription_page(
        *, limit: int = 100, offset: int = 0, search: str | None = None,
        status: str = "all", fields: list[str] | None = None,
    ) -> dict[str, Any]:
        limit, offset = page_args(limit, offset)
        statuses = {"all", "active", "disabled", "expired", "pending_delete", "inactive"}
        if not isinstance(status, str) or status not in statuses:
            raise ToolError(f"status должен быть одним из: {', '.join(sorted(statuses))}")
        allowed = {"user_id", "id", "name", "note", "enabled", "configured_enabled", "is_active",
                   "status", "lifecycle_status", "expires_at", "public_id", "include_sas",
                   "title_override", "traffic_limit_bytes", "hide_traffic_usage", "slug",
                   "drive_sync_status", "activation_enabled", "activation_limit",
                   "activation_devices_count", "activation_links_count"}
        selected = fields or ["user_id", "name", "status", "enabled", "expires_at", "public_id"]
        if fields is not None and (not isinstance(fields, list) or len(fields) > len(allowed)
                                   or any(not isinstance(field, str) for field in fields)):
            raise ToolError("fields должен быть списком имён полей подписки")
        if search is not None and (not isinstance(search, str) or len(search) > 200):
            raise ToolError("search должен быть строкой не длиннее 200 символов")
        if any(field not in allowed for field in selected):
            raise ToolError(f"Неизвестные поля подписки. Разрешены: {', '.join(sorted(allowed))}")
        clauses = ["TRUE"]
        params: list[Any] = []
        if search and search.strip():
            params.append(search.strip().lower())
            clauses.append(f"(strpos(lower(u.name),${len(params)})>0 OR strpos(lower(COALESCE(u.note,'')),${len(params)})>0 OR strpos(lower(COALESCE(u.public_id,'')),${len(params)})>0 OR strpos(CAST(u.id AS TEXT),${len(params)})>0)")
        now_sql = "now()"
        if status == "active":
            clauses.append(f"u.status='active' AND u.enabled AND (u.expires_at IS NULL OR u.expires_at>{now_sql})")
        elif status == "disabled":
            clauses.append("u.status='active' AND NOT u.enabled")
        elif status == "expired":
            clauses.append(f"u.status='active' AND u.enabled AND u.expires_at<={now_sql}")
        elif status == "pending_delete":
            clauses.append("u.status='pending_delete'")
        elif status == "inactive":
            clauses.append("u.status NOT IN ('active','pending_delete')")
        where_sql = " AND ".join(clauses)
        async with main_database() as pool:
            async with pool.acquire() as conn:
                total = int(await conn.fetchval(f"SELECT count(*) FROM users u WHERE {where_sql}", *params) or 0)
                rows = await conn.fetch(f"""SELECT u.*,
                    (a.user_id IS NOT NULL) AS activation_enabled,
                    a.device_limit AS activation_limit,
                    (SELECT count(*) FROM activation_devices d WHERE d.user_id=a.user_id) AS activation_devices_count,
                    (SELECT count(*) FROM activation_devices d WHERE d.user_id=a.user_id AND d.encrypted_link IS NOT NULL) AS activation_links_count
                    FROM users u LEFT JOIN subscription_activation a ON a.user_id=u.id
                    WHERE {where_sql} ORDER BY u.id LIMIT ${len(params)+1} OFFSET ${len(params)+2}""",
                    *params, limit, offset)
        items = [_subscription_status(panel._serialize(row)) for row in rows]
        shaped = [{key: item.get(key) for key in selected} for item in items]
        return {"subscriptions": shaped, "total": total, "limit": limit, "offset": offset,
                "has_more": offset + len(shaped) < total}

    @safe_tool()
    async def get_dashboard() -> dict[str, Any]:
        """Быстро показывает кэшированную сводку /admin; источники обновляются отдельно."""
        return _public(await admin_api("GET", "/api/admin/dashboard?cached=1"))

    @safe_tool()
    async def get_operational_status() -> dict[str, Any]:
        """Возвращает статус БД, провайдеров, Happ и синхронизации из настроек панели."""
        dashboard, settings = await asyncio.gather(
            admin_api("GET", "/api/admin/dashboard?cached=1"),
            admin_api("GET", "/api/admin/settings?cached=1"),
        )
        return _public({"dashboard": dashboard, "settings_status": settings})

    @safe_tool()
    async def list_subscriptions() -> dict[str, Any]:
        """Перечисляет подписки без секретных ссылок и ID Drive. status/is_active учитывают выключатель, срок и удаление; configured_enabled показывает сохранённый переключатель панели."""
        result = await subscription_page(limit=500, offset=0)
        return result

    @safe_tool()
    async def query_subscriptions(
        search: str | None = None, status: str = "all", fields: list[str] | None = None,
        limit: int = 100, offset: int = 0,
    ) -> dict[str, Any]:
        """Ищет подписки и возвращает только выбранные поля. Статус active/disabled/expired учитывает фактический доступ."""
        return await subscription_page(limit=limit, offset=offset, search=search, status=status, fields=fields)

    @safe_tool()
    async def get_subscription(user_id: int) -> dict[str, Any]:
        """Показывает одну подписку без bearer-ссылок. status/is_active отражают доступ сейчас; configured_enabled — сохранённый переключатель панели."""
        user = await raw_subscription(user_id)
        if user is None:
            raise ToolError("Подписка с таким ID не найдена в основной среде. Сначала проверь ID через list_subscriptions.")
        return _subscription_status(user)

    @safe_tool()
    async def find_subscription_by_public_id(public_id: str) -> dict[str, Any]:
        """Точно находит подписку по шестисимвольному ID из описания профиля. Возвращённый user_id подходит для всех инструментов управления."""
        code = _validate_public_id(public_id)
        result = await admin_api("GET", f"/api/admin/users/by-public-id/{code}")
        user = result.get("user")
        if not user:
            raise ToolError("Подписка с таким ID не найдена в основной среде. Возможно, она удалена.")
        return _subscription_status(user)

    @safe_tool()
    async def create_subscription(subscription: dict[str, Any], confirm: bool,
                                  sync_drive: bool = False) -> dict[str, Any]:
        """Создаёт подписку без Happ-лимита устройств через штатную панель. Требует confirm=true."""
        await require_confirm(confirm)
        if not isinstance(subscription, dict) or subscription.get("device_limit") not in (None, ""):
            raise ToolError("Создание Happ-лимита устройств доступно только в админ-панели, не через MCP")
        subscription = dict(subscription)
        # An explicit null prevents the panel's optional default Happ limit
        # from turning this MCP action into an install-counter creation.
        subscription["device_limit"] = None
        result = await admin_api("POST", sync_path("/api/admin/users", sync_drive), subscription)
        return _public_subscription_result(result)

    @safe_tool()
    async def update_subscription(user_id: int, changes: dict[str, Any], confirm: bool,
                                  sync_drive: bool = False) -> dict[str, Any]:
        """Изменяет подписку через штатную логику /admin. Пришли только меняемые поля и confirm=true."""
        await require_confirm(confirm)
        if not isinstance(changes, dict):
            raise ToolError("changes должен быть объектом с полями подписки")
        allowed = {
            "name", "note", "enabled", "expires_at", "title_override",
            "traffic_limit_bytes", "hide_traffic_usage", "include_sas",
            "activation_enabled", "activation_limit",
        }
        if not changes or set(changes) - allowed:
            raise ToolError(f"Изменения должны содержать только поля: {', '.join(sorted(allowed))}")
        current = await raw_subscription(user_id)
        if current is None:
            raise ToolError("Подписка не найдена")
        body = {key: current.get(key) for key in (
            "name", "note", "enabled", "expires_at", "title_override",
            "traffic_limit_bytes", "hide_traffic_usage", "include_sas",
        )}
        body.update(changes)
        if "activation_limit" in changes and "activation_enabled" not in changes:
            if not current.get("activation_enabled"):
                raise ToolError("Для нового лимита включи activation_enabled=true и укажи activation_limit")
            body["activation_enabled"] = True
        if changes.get("activation_enabled") is True and "activation_limit" not in changes:
            if current.get("activation_enabled") and current.get("activation_limit"):
                body["activation_limit"] = current["activation_limit"]
            else:
                raise ToolError("При включении Render-активации укажи activation_limit от 1 до 20")
        result = await admin_api("PUT", sync_path(f"/api/admin/users/{user_id}", sync_drive), body)
        return _public_subscription_result(result)

    @safe_tool()
    async def bulk_update_subscriptions(user_ids: list[int], changes: dict[str, Any], confirm: bool,
                                        sync_drive: bool = False) -> dict[str, Any]:
        """Пакетно меняет подписки. sync_drive=true ставит один targeted Drive sync после всех изменений; legacy защищён."""
        await require_confirm(confirm)
        ids = _validate_ids(user_ids)
        normalized = _validate_bulk_changes(changes, panel)
        async with main_database() as pool:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    rows = await conn.fetch(
                        "SELECT id,name,status,enabled,expires_at,include_sas,hide_traffic_usage,"
                        "traffic_limit_bytes,note,title_override "
                        "FROM users WHERE id=ANY($1::bigint[]) FOR UPDATE", ids,
                    )
                    if len(rows) != len(ids):
                        raise ToolError("Один или несколько ID подписок не найдены")
                    changed_ids: list[int] = []
                    skipped = []
                    update_batches: dict[tuple[str, ...], list[tuple[Any, ...]]] = {}
                    for row in rows:
                        user_id = int(row["id"])
                        if row["status"] != "active":
                            skipped.append(user_id)
                            continue
                        values: dict[str, Any] = {}
                        if set(normalized) & {"name_prefix", "name_suffix", "find_text", "replace_text"}:
                            new_name = _renamed_name(str(row["name"]), normalized)
                            if new_name != row["name"]:
                                values["name"] = new_name
                        for field in ("enabled", "include_sas", "hide_traffic_usage", "note",
                                      "title_override", "traffic_limit_bytes", "expires_at"):
                            if field in normalized:
                                values[field] = normalized[field]
                        if not values:
                            continue
                        columns = tuple(values)
                        update_batches.setdefault(columns, []).append(
                            (user_id, *(values[column] for column in columns)))
                        changed_ids.append(user_id)
                    for columns, batch in update_batches.items():
                        setters = [f"{column}=${index}" for index, column in enumerate(columns, 2)]
                        setters.append("updated_at=now()")
                        await conn.executemany(
                            f"UPDATE users SET {', '.join(setters)} WHERE id=$1", batch,
                        )
        delivery = await direct_drive_sync(changed_ids, sync_drive) if changed_ids else None
        return {"updated": changed_ids, "skipped_inactive": skipped,
                "drive_sync": delivery}

    @safe_tool()
    async def deactivate_subscription(user_id: int, confirm: bool,
                                      sync_drive: bool = False) -> dict[str, Any]:
        """Ставит подписку в очередь удаления; sync_drive=true обновит Drive сразу. Требует confirm=true."""
        await require_confirm(confirm)
        return await admin_api("DELETE", sync_path(f"/api/admin/users/{user_id}", sync_drive))

    @safe_tool()
    async def bulk_deactivate_subscriptions(user_ids: list[int], confirm: bool,
                                            sync_drive: bool = False) -> dict[str, Any]:
        """Ставит выбранные подписки в очередь удаления; sync_drive=true обновит Drive одной пакетной синхронизацией."""
        await require_confirm(confirm)
        ids = _validate_ids(user_ids)
        async with main_database() as pool:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    rows = await conn.fetch(
                        "SELECT id,slug,drive_file_id FROM users WHERE id=ANY($1::bigint[]) FOR UPDATE", ids,
                    )
                    if len(rows) != len(ids):
                        raise ToolError("Один или несколько ID подписок не найдены")
                    if any(row["slug"] == "legacy" or row["drive_file_id"] == panel.LEGACY_DRIVE_FILE_ID for row in rows):
                        raise ToolError("Основная legacy-подписка защищена от массового отключения")
                    await conn.execute(
                        "UPDATE users SET status='pending_delete',enabled=FALSE,updated_at=now() "
                        "WHERE id=ANY($1::bigint[])", ids,
                    )
        delivery = await direct_drive_sync(ids, sync_drive)
        return {"pending_delete": ids, "drive_sync": delivery}

    @safe_tool()
    async def get_subscription_preview(user_id: int) -> dict[str, Any]:
        """Builds the exact client profile preview. It contains live server credentials; use only when needed."""
        content = await admin_api("GET", f"/api/admin/users/{user_id}/preview")
        return {"user_id": user_id, "sensitive_profile": True, "content": str(content)[:200_000]}

    @safe_tool()
    async def get_subscription_link(user_id: int, kind: Literal["drive", "limited", "activation"]) -> dict[str, Any]:
        """Returns a private bearer link only on explicit request. Kinds: drive, limited, activation."""
        user = await raw_subscription(user_id)
        if user is None:
            raise ToolError("Подписка не найдена")
        if kind == "drive":
            file_id = user.get("drive_file_id")
            value = (panel._drive_subscription_link(file_id)
                     if file_id and os.getenv("DRIVE_API_KEY", "") else None)
            pending = not value
        elif kind == "limited":
            value = user.get("limited_link")
            pending = not value
        else:
            value = user.get("activation_url") if user.get("activation_enabled") else None
            pending = not value
        return {"user_id": user_id, "kind": kind, "link": value, "pending": pending,
                "sensitive_bearer_link": bool(value)}

    @safe_tool()
    async def list_activations() -> dict[str, Any]:
        """Shows activation limits, registered browser slots and sync readiness; hides activation bearer URLs."""
        result = await admin_api("GET", "/api/admin/activations")
        safe_result = _public(result)
        if isinstance(safe_result, dict):
            safe_result["activations"] = [
                _subscription_status(user) for user in result.get("activations", [])
            ]
        return safe_result

    @safe_tool()
    async def set_activation_limit(user_id: int, limit: int, confirm: bool) -> dict[str, Any]:
        """Sets a Render activation slot limit from 1 to 20; lowering it removes newest slots. Requires confirm=true."""
        await require_confirm(confirm)
        _validate_ids([user_id])
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ToolError("Лимит Render-активации должен быть от 1 до 20")
        user = await raw_subscription(user_id)
        if user is None:
            raise ToolError("Подписка не найдена")
        if not user.get("activation_enabled"):
            raise ToolError("Render-активация не включена для этой подписки. Сначала включи её в настройках подписки.")
        return await admin_api("PUT", f"/api/admin/users/{user_id}/activation/limit", {"limit": limit})

    @safe_tool()
    async def bulk_set_activation_limits(user_ids: list[int], limit: int, confirm: bool) -> dict[str, Any]:
        """Applies a 1–20 Render slot limit to several activation-enabled subscriptions in one database transaction."""
        await require_confirm(confirm)
        ids = _validate_ids(user_ids)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ToolError("Лимит Render-активации должен быть от 1 до 20")
        async with main_database() as pool:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    existing = await conn.fetch(
                        "SELECT user_id FROM subscription_activation WHERE user_id=ANY($1::bigint[]) FOR UPDATE", ids,
                    )
                    found = {int(row["user_id"]) for row in existing}
                    if found != set(ids):
                        raise ToolError("Все выбранные подписки должны иметь включённую Render-активацию")
                    await conn.execute("""WITH ranked AS (
                            SELECT user_id,device_hash,
                                row_number() OVER (PARTITION BY user_id ORDER BY registered_at,device_hash) AS slot
                            FROM activation_devices WHERE user_id=ANY($1::bigint[])
                        )
                        DELETE FROM activation_devices d USING ranked r
                        WHERE d.user_id=r.user_id AND d.device_hash=r.device_hash AND r.slot>$2""", ids, limit)
                    await conn.execute(
                        "UPDATE subscription_activation SET device_limit=$2,updated_at=now() "
                        "WHERE user_id=ANY($1::bigint[])", ids, limit,
                    )
        return {"updated": ids, "limit": limit}

    @safe_tool()
    async def reset_activation(user_id: int, confirm: bool, sync_drive: bool = False) -> dict[str, Any]:
        """Clears registered browser slots while retaining the same activation URL. Requires confirm=true."""
        await require_confirm(confirm)
        return _public(await admin_api("POST", sync_path(f"/api/admin/users/{user_id}/activation/reset", sync_drive), {}))

    @safe_tool()
    async def remove_activation_device(user_id: int, device_id: str, confirm: bool,
                                       sync_drive: bool = False) -> dict[str, Any]:
        """Removes one registered browser slot, freeing one place without resetting other devices. Requires confirm=true."""
        await require_confirm(confirm)
        _validate_ids([user_id])
        if not isinstance(device_id, str) or not re.fullmatch(r"[a-f0-9]{64}", device_id):
            raise ToolError("device_id должен быть 64-символьным идентификатором из списка активаций")
        return _public(await admin_api(
            "DELETE", sync_path(f"/api/admin/users/{user_id}/activation/devices/{device_id}", sync_drive)
        ))

    @safe_tool()
    async def retry_activation_sync(user_id: int, confirm: bool) -> dict[str, Any]:
        """Retries immediate Apps Script delivery for one activated subscription. Requires confirm=true."""
        await require_confirm(confirm)
        return await admin_api("POST", f"/api/admin/users/{user_id}/activation/retry", {})

    @safe_tool()
    async def list_servers(
        limit: int = 50, offset: int = 0, search: str | None = None, source: str = "all",
    ) -> dict[str, Any]:
        """Быстро читает каталог серверов напрямую из БД страницами; не запускает обновление источников."""
        return await server_page(limit=limit, offset=offset, search=search, source=source)

    @safe_tool()
    async def query_servers(
        fields: list[str], limit: int = 50, offset: int = 0,
        search: str | None = None, source: str = "all",
    ) -> dict[str, Any]:
        """Возвращает только запрошенные поля серверов: server_id, name, original_name, custom_name, hidden, global_hidden, source, sort_order, provider_order, present_upstream."""
        if not fields:
            raise ToolError("Укажи хотя бы одно поле")
        return await server_page(fields=fields, limit=limit, offset=offset, search=search, source=source)

    @safe_tool()
    async def search_servers(
        query: str, fields: list[str] | None = None, limit: int = 50,
        offset: int = 0, source: str = "all",
    ) -> dict[str, Any]:
        """Находит сервера по ID, исходному или заданному имени; возвращает указанное количество результатов."""
        if not isinstance(query, str) or not query.strip():
            raise ToolError("query не может быть пустым")
        return await server_page(fields=fields, limit=limit, offset=offset, search=query, source=source)

    @safe_tool()
    async def update_server(
        server_id: str, custom_name: str | None, hidden: bool, sort_order: int,
        confirm: bool, sync_drive: bool = False,
    ) -> dict[str, Any]:
        """Изменяет имя, видимость или порядок сервера для всех. Drive обновляется при sync_drive=true."""
        await require_confirm(confirm)
        _validate_server_ids([server_id])
        if not isinstance(hidden, bool):
            raise ToolError("hidden должен быть true или false")
        if isinstance(sort_order, bool) or not isinstance(sort_order, int) or not -100_000 <= sort_order <= 100_000:
            raise ToolError("sort_order должен быть целым числом от -100000 до 100000")
        if custom_name is not None and (not isinstance(custom_name, str) or len(custom_name) > 200):
            raise ToolError("custom_name должен быть строкой не длиннее 200 символов или null")
        result = await admin_api("PUT", sync_path(f"/api/admin/servers/{_path_part(server_id)}", sync_drive), {
            "custom_name": custom_name, "hidden": hidden, "sort_order": sort_order,
        })
        if isinstance(result, dict) and isinstance(result.get("server"), dict):
            server = result["server"]
            server["server_id"] = server.pop("id", server_id)
        return result

    @safe_tool()
    async def bulk_update_servers(servers: list[dict[str, Any]], confirm: bool,
                                  sync_drive: bool = False) -> dict[str, Any]:
        """Пакетно задаёт имя, видимость и порядок серверов. Drive обновляется при sync_drive=true."""
        await require_confirm(confirm)
        updates = server_edits(servers, global_edit=True)
        return await admin_api("POST", sync_path("/api/admin/servers/batch", sync_drive), {"servers": updates})

    @safe_tool()
    async def bulk_rename_servers(
        server_ids: list[str], prefix: str = "", suffix: str = "", find_text: str = "",
        replace_text: str = "", confirm: bool = False, sync_drive: bool = False,
    ) -> dict[str, Any]:
        """Переименовывает выбранные серверы через префикс/суффикс или замену текста; sync_drive включает доставку."""
        await require_confirm(confirm)
        ids = _validate_server_ids(server_ids)
        if any(not isinstance(value, str) for value in (prefix, suffix, find_text, replace_text)):
            raise ToolError("prefix, suffix, find_text и replace_text должны быть строками")
        if not prefix and not suffix and not find_text:
            raise ToolError("Укажи prefix, suffix или find_text для переименования")
        catalog = await server_page(fields=["server_id", "name", "original_name", "custom_name", "hidden", "sort_order"],
                                    limit=500, offset=0)
        selected = {str(item["server_id"]): item for item in catalog.get("servers", []) if str(item.get("server_id")) in set(ids)}
        if len(selected) != len(ids):
            raise ToolError("Один или несколько серверов отсутствуют в каталоге")
        items = []
        for server_id in ids:
            server = selected[server_id]
            base_name = str(server.get("custom_name") or server.get("original_name") or server.get("name") or "")
            if find_text:
                base_name = base_name.replace(find_text, replace_text)
            name = (prefix + base_name + suffix)[:200]
            items.append({"server_id": server_id, "custom_name": name,
                          "hidden": bool(server.get("hidden")), "sort_order": int(server.get("sort_order", 0))})
        return await admin_api("POST", sync_path("/api/admin/servers/batch", sync_drive), {"servers": items})

    @safe_tool()
    async def bulk_set_server_visibility(server_ids: list[str], hidden: bool, confirm: bool,
                                         sync_drive: bool = False) -> dict[str, Any]:
        """Показывает или скрывает выбранные серверы у всех пользователей; sync_drive включает доставку."""
        await require_confirm(confirm)
        if not isinstance(hidden, bool):
            raise ToolError("hidden должен быть true или false")
        return await admin_api("POST", sync_path("/api/admin/servers/bulk", sync_drive), {
            "server_ids": _validate_server_ids(server_ids), "hidden": hidden,
        })

    @safe_tool()
    async def refresh_server_sources(confirm: bool, sync_drive: bool = False) -> dict[str, Any]:
        """Обновляет оба источника и каталог. sync_drive=true отдельно запускает обновление профилей."""
        await require_confirm(confirm)
        return await admin_api("POST", sync_path("/api/admin/servers/refresh", sync_drive), {})

    @safe_tool()
    async def clear_server_cache(confirm: bool, sync_drive: bool = False) -> dict[str, Any]:
        """Перестраивает каталог из обоих источников, сохраняя имена и видимость. sync_drive включает обновление профилей."""
        await require_confirm(confirm)
        return await admin_api("POST", sync_path("/api/admin/cache/refresh", sync_drive), {})

    @safe_tool()
    async def list_subscription_servers(user_id: int) -> dict[str, Any]:
        """Быстро показывает каталог с именами и настройками видимости этой подписки."""
        _validate_ids([user_id])
        async with main_database() as pool:
            async with pool.acquire() as conn:
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM users WHERE id=$1)", user_id):
                    raise ToolError("Подписка не найдена")
                rows = await conn.fetch("""SELECT s.id AS server_id,s.original_name,
                    COALESCE(us.custom_name,s.custom_name,s.original_name) AS name,
                    us.custom_name AS custom_name,us.hidden AS user_hidden,s.hidden AS global_hidden,
                    COALESCE(us.hidden,s.hidden) AS hidden,s.source,s.sort_order,s.present_upstream
                    FROM servers s LEFT JOIN user_servers us ON us.user_id=$1 AND us.server_id=s.id
                    WHERE s.present_upstream=TRUE
                    ORDER BY CASE WHEN s.source='sas' THEN 1 ELSE 0 END,s.sort_order,s.id""", user_id)
        return {"user_id": user_id, "servers": [panel._serialize(row) for row in rows]}

    @safe_tool()
    async def set_subscription_visible_servers(
        user_id: int, server_ids: list[str], confirm: bool, sync_drive: bool = False,
    ) -> dict[str, Any]:
        """Оставляет в профиле пользователя только выбранные серверы; остальные скрывает только у него."""
        await require_confirm(confirm)
        _validate_ids([user_id])
        ids = _validate_server_ids(server_ids)
        async with main_database() as pool:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    include_sas = await conn.fetchval("SELECT include_sas FROM users WHERE id=$1", user_id)
                    if include_sas is None:
                        raise ToolError("Подписка не найдена")
                    found = await conn.fetchval("SELECT count(*) FROM servers WHERE present_upstream=TRUE AND id=ANY($1::text[])", ids)
                    if int(found or 0) != len(ids):
                        raise ToolError("Один или несколько выбранных серверов отсутствуют в каталоге")
                    includes_sas = await conn.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM servers WHERE id=ANY($1::text[]) AND source='sas')", ids)
                    if includes_sas and not bool(include_sas):
                        raise ToolError("Подписка исключает SAS-серверы. Сначала включи include_sas=true.")
                    await conn.execute("""INSERT INTO user_servers(user_id,server_id,hidden,custom_name)
                        SELECT $1,id,NOT (id=ANY($2::text[])),NULL FROM servers WHERE present_upstream=TRUE
                        ON CONFLICT(user_id,server_id) DO UPDATE SET hidden=EXCLUDED.hidden""", user_id, ids)
        return {"user_id": user_id, "visible_server_ids": ids, "drive_sync": await direct_drive_sync([user_id], sync_drive)}

    @safe_tool()
    async def bulk_update_subscription_servers(
        user_id: int, servers: list[dict[str, Any]], confirm: bool, sync_drive: bool = False,
    ) -> dict[str, Any]:
        """Пакетно меняет имена и видимость серверов одной подписки; sync_drive включает доставку."""
        await require_confirm(confirm)
        _validate_ids([user_id])
        updates = server_edits(servers, global_edit=False)
        return await admin_api("POST", sync_path(f"/api/admin/users/{user_id}/servers/batch", sync_drive), {"servers": updates})

    @safe_tool()
    async def add_placeholder_server(
        name: str, user_ids: list[int] | None = None, all_users: bool = False,
        confirm: bool = False, sync_drive: bool = False,
    ) -> dict[str, Any]:
        """Добавляет нерабочую именованную заглушку в подписки выбранных пользователей или всех пользователей."""
        await require_confirm(confirm)
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ToolError("name должен содержать от 1 до 120 символов")
        if all_users == bool(user_ids):
            raise ToolError("Укажи либо all_users=true, либо список user_ids")
        ids = None if all_users else _validate_ids(user_ids or [])
        async with main_database() as pool:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    if all_users:
                        row = await conn.fetchrow(
                            "INSERT INTO subscription_stubs(user_id,name) VALUES(NULL,$1) RETURNING id,user_id,name,created_at",
                            name.strip(),
                        )
                        targets = [int(item["id"]) for item in await conn.fetch(
                            "SELECT id FROM users WHERE status='active' ORDER BY id")]
                    else:
                        found = await conn.fetchval("SELECT count(*) FROM users WHERE id=ANY($1::bigint[])", ids)
                        if int(found or 0) != len(ids):
                            raise ToolError("Один или несколько пользователей не найдены")
                        rows = await conn.fetch("""INSERT INTO subscription_stubs(user_id,name)
                            SELECT id,$2 FROM users WHERE id=ANY($1::bigint[]) RETURNING id,user_id,name,created_at""", ids, name.strip())
                        targets = ids
        return {"placeholders": [panel._serialize(row) for row in ([row] if all_users else rows)],
                "scope": "all_users" if all_users else "selected_users", "user_ids": targets,
                "drive_sync": await direct_drive_sync(None if all_users else targets, sync_drive)}

    @safe_tool()
    async def list_placeholder_servers(user_id: int | None = None) -> dict[str, Any]:
        """Показывает глобальные и персональные заглушки; при user_id — только применимые к этому профилю."""
        if user_id is not None:
            _validate_ids([user_id])
        async with main_database() as pool:
            async with pool.acquire() as conn:
                if user_id is not None and not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM users WHERE id=$1)", user_id):
                    raise ToolError("Подписка не найдена")
                if user_id is None:
                    rows = await conn.fetch("SELECT id,user_id,name,created_at FROM subscription_stubs ORDER BY id")
                else:
                    rows = await conn.fetch("""SELECT id,user_id,name,created_at FROM subscription_stubs
                        WHERE user_id IS NULL OR user_id=$1 ORDER BY id""", user_id)
        return {"placeholders": [panel._serialize(row) for row in rows]}

    @safe_tool()
    async def remove_placeholder_server(
        placeholder_id: int, confirm: bool, sync_drive: bool = False,
    ) -> dict[str, Any]:
        """Удаляет заглушку по её ID и при sync_drive=true обновляет затронутые профили."""
        await require_confirm(confirm)
        if isinstance(placeholder_id, bool) or not isinstance(placeholder_id, int) or placeholder_id < 1:
            raise ToolError("placeholder_id должен быть положительным целым числом")
        async with main_database() as pool:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    row = await conn.fetchrow("DELETE FROM subscription_stubs WHERE id=$1 RETURNING user_id", placeholder_id)
                    if row is None:
                        raise ToolError("Заглушка не найдена")
                    targets = ([int(item["id"]) for item in await conn.fetch("SELECT id FROM users WHERE status='active'")]
                               if row["user_id"] is None else [int(row["user_id"])])
        return {"removed": placeholder_id, "drive_sync": await direct_drive_sync(
            None if row["user_id"] is None else targets, sync_drive)}

    @safe_tool()
    async def get_maintenance_mode() -> dict[str, Any]:
        """Показывает состояние техработ и список подписок, которые можно оставить рабочими."""
        return await admin_api("GET", "/api/admin/maintenance")

    @safe_tool()
    async def set_maintenance_mode(
        enabled: bool, exempt_user_ids: list[int] | None = None, confirm: bool = False,
    ) -> dict[str, Any]:
        """Включает или завершает техработы и сразу обновляет Drive. Указанные ID остаются обычными; прочие активные подписки получают три временные заглушки. Без exempt_user_ids текущий список исключений сохраняется; передай [] чтобы очистить его."""
        await require_confirm(confirm)
        if not isinstance(enabled, bool):
            raise ToolError("enabled должен быть true или false")
        ids = exempt_user_ids
        if ids is not None:
            if not isinstance(ids, list):
                raise ToolError("exempt_user_ids должен быть списком ID подписок")
            if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in ids):
                raise ToolError("exempt_user_ids должен содержать положительные целые ID")
            if len(ids) != len(set(ids)):
                raise ToolError("exempt_user_ids содержит повторяющиеся ID")
        return await admin_api("PUT", "/api/admin/maintenance", {
            "enabled": enabled, "exempt_user_ids": ids,
        })

    @safe_tool()
    async def get_settings() -> dict[str, Any]:
        """Reads primary panel configuration and safe integration readiness flags."""
        return await admin_api("GET", "/api/admin/settings?cached=1")

    @safe_tool()
    async def list_recent_events() -> dict[str, Any]:
        """Показывает последние 10 изменений панели и MCP без закрытых значений."""
        return await admin_api("GET", "/api/admin/events")

    @safe_tool()
    async def undo_event(event_id: int, confirm: bool) -> dict[str, Any]:
        """Отменяет событие из последних 10, если затронутые поля не менялись позже. Требует confirm=true."""
        await require_confirm(confirm)
        if isinstance(event_id, bool) or not isinstance(event_id, int) or event_id < 1:
            raise ToolError("event_id должен быть положительным целым числом")
        return await admin_api("POST", f"/api/admin/events/{event_id}/undo", {})

    @safe_tool()
    async def update_settings(values: dict[str, Any], confirm: bool,
                              sync_drive: bool = False) -> dict[str, Any]:
        """Updates allowed panel settings using the existing validation and profile delivery logic. Requires confirm=true."""
        await require_confirm(confirm)
        if not isinstance(values, dict) or not values:
            raise ToolError("Передай хотя бы одну настройку")
        if "device_limit_for_new_users" in values:
            raise ToolError("Настройка Happ-лимита для новых подписок доступна только в админ-панели, не через MCP")
        return _public(await admin_api("PUT", sync_path("/api/admin/settings", sync_drive), {"values": values}))

    @safe_tool()
    async def sync_drive_now(confirm: bool) -> dict[str, Any]:
        """Runs immediate synchronization for all profiles through the configured Apps Script integration."""
        await require_confirm(confirm)
        return await admin_api("POST", "/api/admin/drive/sync", {})

    service_host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip().lower() or "zeva-online.onrender.com"
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[service_host, "localhost:*", "127.0.0.1:*", "[::1]:*"],
        allowed_origins=[f"https://{service_host}", "http://localhost:*", "http://127.0.0.1:*", "http://[::1]:*"],
    )
    base_path = f"/mcp/agent/{secret}"
    child_app = mcp.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        transport_security=security,
    )
    async def gated_mcp_app(scope, receive, send):
        if scope.get("type") != "http":
            await child_app(scope, receive, send)
            return
        context = panel._test_environment.set(False)
        try:
            pool = await panel.state.db()
            if pool is None:
                enabled = None
            else:
                async with pool.acquire() as conn:
                    enabled = await panel._mcp_enabled_from_connection(conn)
        except Exception as exc:
            log.warning("MCP access state could not be read (%s)", type(exc).__name__)
            enabled = None
        finally:
            panel._test_environment.reset(context)

        if enabled is not True:
            message = ("MCP сервер отключен администратором" if enabled is False
                       else "Не удалось проверить состояние MCP; запрос отклонён")
            body = json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")
            await send({"type": "http.response.start", "status": 503, "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"cache-control", b"no-store"),
                (b"content-length", str(len(body)).encode("ascii")),
            ]})
            await send({"type": "http.response.body", "body": body})
            return
        await child_app(scope, receive, send)

    app.mount(base_path, gated_mcp_app, name="mcp-agent")
    mount_index = next(index for index, route in enumerate(app.router.routes)
                       if isinstance(route, Mount) and route.path == base_path)
    app.router.routes.insert(mount_index, _ExactPathASGIRoute(base_path, gated_mcp_app))

    previous_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def combined_lifespan(application):
        try:
            async with previous_lifespan(application):
                async with mcp.session_manager.run():
                    yield
        finally:
            await admin_client.aclose()

    app.router.lifespan_context = combined_lifespan
    log.info("MCP admin endpoint mounted (secret hidden)")
    return True


def _validate_public_id(public_id: str) -> str:
    if not isinstance(public_id, str):
        raise ToolError("public_id должен состоять из шести букв или цифр")
    code = public_id.strip().upper()
    if not re.fullmatch(r"[A-HJ-NP-Z2-9]{6}", code):
        raise ToolError("public_id должен состоять ровно из шести букв или цифр")
    return code


def _validate_ids(user_ids: list[int], *, max_count: int = _MAX_MCP_IDS) -> list[int]:
    if not isinstance(user_ids, list) or not user_ids or len(user_ids) > max_count:
        raise ToolError(f"Передай от 1 до {max_count} ID")
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in user_ids):
        raise ToolError("ID должны быть положительными целыми числами")
    if len(set(user_ids)) != len(user_ids):
        raise ToolError("В списке есть повторяющиеся ID")
    return user_ids


def _validate_server_ids(server_ids: list[str]) -> list[str]:
    if not isinstance(server_ids, list) or not server_ids or len(server_ids) > 500:
        raise ToolError("Передай от 1 до 500 ID серверов")
    if any(not isinstance(value, str) or not value or len(value) > 200 for value in server_ids):
        raise ToolError("Каждый ID сервера должен быть строкой длиной 1–200 символов")
    if len(set(server_ids)) != len(server_ids):
        raise ToolError("В списке есть повторяющиеся серверы")
    return server_ids


def _path_part(value: str) -> str:
    from urllib.parse import quote

    if not value or len(value) > 200:
        raise ToolError("Некорректный ID сервера")
    return quote(value, safe="")


def _validate_bulk_changes(changes: dict[str, Any], panel) -> dict[str, Any]:
    allowed = {
        "enabled", "include_sas", "hide_traffic_usage", "expires_at", "note", "title_override",
        "traffic_limit_bytes", "name_prefix", "name_suffix",
        "find_text", "replace_text",
    }
    if not isinstance(changes, dict) or not changes or set(changes) - allowed:
        raise ToolError(f"Массово разрешены только поля: {', '.join(sorted(allowed))}")
    result = dict(changes)
    for field in ("enabled", "include_sas", "hide_traffic_usage"):
        if field in result and not isinstance(result[field], bool):
            raise ToolError(f"{field} должен быть логическим значением")
    for field, limit in (("note", 2000), ("title_override", 200),
                         ("name_prefix", 120), ("name_suffix", 120), ("find_text", 200),
                         ("replace_text", 200)):
        if field in result and result[field] is not None and (not isinstance(result[field], str)
                or len(result[field]) > limit):
            raise ToolError(f"Некорректное значение {field}")
    if "traffic_limit_bytes" in result and result["traffic_limit_bytes"] is not None:
        value = result["traffic_limit_bytes"]
        if isinstance(value, bool) or not isinstance(value, int) or not 1_000_000 <= value <= 1_000_000_000_000:
            raise ToolError("traffic_limit_bytes должен быть от 1 МБ до 1 ТБ или null")
    if "expires_at" in result and result["expires_at"] is not None:
        value = result["expires_at"]
        if not isinstance(value, str):
            raise ToolError("expires_at должен быть ISO 8601 строкой или null")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ToolError("expires_at должен быть корректной ISO 8601 датой") from exc
        result["expires_at"] = panel._expiry_utc(parsed)
    if "replace_text" in result and "find_text" not in result:
        raise ToolError("replace_text можно передать только вместе с find_text")
    if "find_text" in result and result["find_text"] == "":
        raise ToolError("find_text не может быть пустым")
    if any(field in result for field in ("name_prefix", "name_suffix", "find_text", "replace_text")):
        result.setdefault("name_prefix", "")
        result.setdefault("name_suffix", "")
        result.setdefault("find_text", "")
        result.setdefault("replace_text", "")
        for field in ("name_prefix", "name_suffix", "find_text", "replace_text"):
            if result[field] is None:
                result[field] = ""
    if result.get("note", None) is None and "note" in result:
        result["note"] = ""
    return result


def _renamed_name(name: str, changes: dict[str, Any]) -> str:
    if changes.get("find_text"):
        name = name.replace(changes.get("find_text", ""), changes.get("replace_text", ""))
    name = changes.get("name_prefix", "") + name + changes.get("name_suffix", "")
    name = name.strip()
    if not name or len(name) > 120:
        raise ToolError("Массовое переименование создаёт пустое имя или имя длиннее 120 символов")
    return name


