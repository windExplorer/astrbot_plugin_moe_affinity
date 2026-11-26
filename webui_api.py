"""控制台后端路由（AstrBot 插件 Page 的桥接 API）。

路由前缀 ``/astrbot_plugin_moe_affinity``，前端通过 ``window.AstrBotPluginPage`` 的
``apiGet/apiPost`` 调用，由 Dashboard 转发（不要用裸 fetch，sandbox iframe 里会 CORS 失败）。

返回信封必须遵循 AstrBot 的桥接约定：

- 成功 → ``{"status": "ok", "data": <payload>}``（Dashboard 只把 ``data`` 转发给前端）
- 失败 → ``{"status": "error", "message": "..."}``（Dashboard 直接抛错）

路由一律用**查询参数**传 id（``/user?id=123``），不用路径参数：桥接层对路径参数的处理
在各版本里不完全一致，查询参数没有这个问题。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from astrbot.api import logger

try:  # quart 是 AstrBot 的运行期依赖
    from quart import request
except Exception:  # pragma: no cover - 仅本地静态检查时缺失
    request = None  # type: ignore

from . import checkin_sync, migrate_self_learning, personas, rules_info, stardust_sync, store

ROUTE_PREFIX = "/astrbot_plugin_moe_affinity"
PLUGIN_ROOT = Path(__file__).resolve().parent


# ---------------------------------------------------------------------- 工具
def ok(data: Any = None) -> dict:
    return {"status": "ok", "data": data}


def err(message: str) -> dict:
    return {"status": "error", "message": message}


def _q(name: str, default: str = "") -> str:
    try:
        if request is None:
            return default
        return (request.args.get(name) or default).strip()
    except Exception:
        return default


def _qi(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(_q(name) or default)))
    except Exception:
        return default


def _qb(name: str, default: bool = False) -> bool:
    raw = _q(name, "1" if default else "0").lower()
    return raw in ("1", "true", "yes", "on")


async def _payload() -> dict:
    try:
        if request is None:
            return {}
        return await request.get_json(silent=True) or {}
    except Exception:
        return {}


def _load_schema() -> dict:
    try:
        return json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"[moe_affinity] 读取配置 schema 失败: {exc}")
        return {}


def _flatten(schema: dict, prefix: str = "") -> list[dict]:
    """把嵌套 schema 摊平成点号键，供前端按分组渲染。"""
    out: list[dict] = []
    for key, node in schema.items():
        path = f"{prefix}{key}"
        if node.get("type") == "object":
            out.extend(_flatten(node.get("items") or {}, path + "."))
        else:
            out.append({"key": path, "spec": node})
    return out


def _get_nested(cfg: Any, path: str, default: Any = None) -> Any:
    node = cfg
    for part in path.split("."):
        if not isinstance(node, dict):
            return default
        node = node.get(part)
    return default if node is None else node


def _set_nested(cfg: Any, path: str, value: Any) -> None:
    parts = path.split(".")
    node = cfg
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def _coerce(spec: dict, value: Any) -> Any:
    kind = spec.get("type", "string")
    if kind == "bool":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if kind == "int":
        return int(float(value))
    if kind == "float":
        return float(value)
    if kind == "list":
        if isinstance(value, list):
            return [str(item) for item in value if str(item).strip()]
        text = str(value or "").replace("，", ",")
        return [item.strip() for item in text.split(",") if item.strip()]
    text = str(value if value is not None else "")
    options = spec.get("options")
    if isinstance(options, list) and options and text not in options:
        raise ValueError(f"取值必须是 {options} 之一")
    return text


async def _current_default(plugin) -> dict:
    """当前默认人格详情：先读配置，再用 AstrBot 核心自己的 API 交叉验证。

    v0.15.1 实测用户环境里插件拼 key 的方式两条路径都读空，只能回落到启动快照
    拿到旧值。核心的 ``get_default_persona_v3`` 用它自己的 acm 读配置，不经过
    插件对结构的任何假设，因此以它为准；只有核心给出真实人格 id 时才覆盖，
    内置 ``default`` 兜底值不算。
    """
    try:
        detail = personas.default_persona_detail(plugin.context)
    except Exception as exc:
        detail = {
            "persona_id": personas.DEFAULT_PERSONA,
            "source": f"error: {type(exc).__name__}: {exc}",
            "probes": [],
        }
    probes = detail.setdefault("probes", [])
    core_pid = ""
    try:
        core_pid = await personas.async_default_persona(plugin.context)
    except Exception as exc:
        probes.append({
            "source": "persona_manager.get_default_persona_v3",
            "error": f"{type(exc).__name__}: {exc}",
        })
    detail["core_persona_id"] = core_pid
    probes.append({
        "source": "persona_manager.get_default_persona_v3 (核心 API)",
        "persona_id": core_pid or "空",
    })
    if core_pid and core_pid != personas.DEFAULT_PERSONA and core_pid != detail["persona_id"]:
        detail["persona_id"] = core_pid
        detail["source"] = "persona_manager.get_default_persona_v3 (核心 API)"
    return detail


def _sync_personas(plugin) -> int:
    """按 AstrBot 当前人格列表补建缺失的角色映射（幂等、纯本地 DB）。

    角色原本只在 ``initialize()`` 的 ``_seed_roles()`` 预建、或来消息时按需建；
    WebUI 里新建人格 / 改默认人格插件收不到通知，控制台就一直看不到它。
    角色相关接口每次读列表时补一次，新建人格不用重启 AstrBot 也会出现。
    """
    created = 0
    try:
        manager = getattr(plugin.context, "persona_manager", None)
        for persona in getattr(manager, "personas_v3", []) or []:
            name = str(persona.get("name") or "").strip()
            if not name:
                continue
            if plugin.store.role_of_persona(name) is None:
                plugin.store.ensure_role(name, name)
                created += 1
    except Exception as exc:
        logger.debug(f"[moe_affinity] 同步人格列表失败（忽略）: {exc}")
    return created


def _default_role(plugin, default_pid: str) -> str | None:
    try:
        return plugin.store.role_of_persona(default_pid) if default_pid else None
    except Exception:
        return None


async def _resolve_role(plugin, role: str | None = None) -> str:
    """没传 role 时取「当前默认人格对应的角色」，而不是库里最早建的那个。

    老实现取 ``list_roles()[0]``，而列表按 created_at 升序 —— 换了默认人格后
    控制台总览/用户列表仍锁死在最初的角色上，看上去像「没切换」。
    这里与角色页共用 ``_current_default()``，保证默认视角和显示的人格同源。
    """
    role_id = (role or "").strip()
    if role_id:
        return role_id
    detail = await _current_default(plugin)
    default_role = _default_role(plugin, detail["persona_id"])
    if default_role:
        return default_role
    roles = plugin.store.list_roles()
    if roles:
        return roles[0]["role_id"]
    return plugin.store.ensure_role("default", "default")


# ---------------------------------------------------------------------- 只读
async def h_ping(plugin) -> dict:
    roles = plugin.store.list_roles()
    return ok(
        {
            "plugin": plugin.__class__.__module__,
            "version": plugin.plugin_version,
            "api_version": plugin.api.API_VERSION,
            "db_ready": plugin.store.ping(),
            "data_dir": str(plugin.data_dir),
            "roles": len(roles),
            "server_time": int(time.time()),
        }
    )


async def _bound_personas(plugin) -> dict[str, int]:
    """统计「有人格绑定的会话数」：人格 → 会话数。

    AstrBot 的会话（conversation）各自绑定 persona_id，这是「这个角色正在被用」的
    最直接证据——比「有没有分数记录」准，因为刚导入数据时还没人聊过。
    """
    counts: dict[str, int] = {}
    try:
        manager = plugin.context.conversation_manager
        conversations = await manager.get_conversations()
    except Exception as exc:
        logger.debug(f"[moe_affinity] 读取会话绑定失败（按无绑定处理）: {exc}")
        conversations = []
    for conversation in conversations or []:
        persona_id = str(getattr(conversation, "persona_id", "") or "").strip()
        if persona_id:
            counts[persona_id] = counts.get(persona_id, 0) + 1

    # 还有一类没写进 conversation：umo 级的强制人格（session_service_config.persona_id）。
    # 这种会话的 conversation.persona_id 可能是空的，只看会话会漏掉它。
    try:
        from astrbot.api import sp

        prefs = await sp.session_get(None, "session_service_config")
        for pref in prefs or []:
            value = getattr(pref, "value", None)
            config = value.get("val") if isinstance(value, dict) else None
            if not isinstance(config, dict):
                continue
            persona_id = str(config.get("persona_id") or "").strip()
            if persona_id:
                counts[persona_id] = counts.get(persona_id, 0) + 1
    except Exception as exc:
        logger.debug(f"[moe_affinity] 读取会话级人格覆盖失败（忽略）: {exc}")
    return counts


async def _binding_rows(plugin) -> list[dict]:
    """列出所有显式绑定了人格的会话（conversation + umo 级覆盖两处）。

    v0.16.0：给控制台提供「在 WebUI 里改绑」的读取侧。同一个 umo 两处都有值时
    合并成一行并标 source=both，避免前端重复渲染、也便于发现两处值打架。
    """
    rows: dict[str, dict] = {}
    manager = getattr(plugin.context, "conversation_manager", None)
    try:
        conversations = await manager.get_conversations() if manager else []
    except Exception as exc:
        logger.debug(f"[moe_affinity] 读取会话绑定失败: {exc}")
        conversations = []
    for conv in conversations or []:
        umo = str(getattr(conv, "user_id", "") or "").strip()
        pid = str(getattr(conv, "persona_id", "") or "").strip()
        if not umo or not pid:
            continue
        rows[umo] = {
            "umo": umo,
            "title": str(getattr(conv, "title", "") or ""),
            "conversation_id": str(getattr(conv, "cid", "") or ""),
            "persona_id": pid,
            "session_config_persona": "",
            "source": "conversation",
        }

    try:
        from astrbot.api import sp

        prefs = await sp.session_get(None, "session_service_config")
    except Exception as exc:
        logger.debug(f"[moe_affinity] 读取会话级人格覆盖失败: {exc}")
        prefs = []
    for pref in prefs or []:
        umo = str(getattr(pref, "scope_id", "") or "").strip()
        value = getattr(pref, "value", None)
        cfg = value.get("val") if isinstance(value, dict) else None
        if not isinstance(cfg, dict):
            continue
        pid = str(cfg.get("persona_id") or "").strip()
        if not umo or not pid:
            continue
        if umo in rows:
            rows[umo]["source"] = "both"
            rows[umo]["session_config_persona"] = pid
        else:
            rows[umo] = {
                "umo": umo,
                "title": "",
                "conversation_id": "",
                "persona_id": pid,
                "session_config_persona": pid,
                "source": "session_config",
            }

    items = list(rows.values())
    for row in items:
        role_id = plugin.store.role_of_persona(row["persona_id"])
        row["role_id"] = role_id or ""
        row["role_name"] = str(plugin.store.role_alias(role_id) or "") if role_id else ""
        row["is_system"] = row["persona_id"] == personas.NONE_PERSONA
    items.sort(key=lambda item: (not item["is_system"], item["persona_id"], item["umo"]))
    return items


async def h_role_bindings(plugin) -> dict:
    """角色页「会话绑定管理」：列出所有显式绑定人格的会话。"""
    items = await _binding_rows(plugin)
    detail = await _current_default(plugin)
    return ok({
        "items": items,
        "total": len(items),
        "default_persona": detail["persona_id"],
    })


async def h_role_bindings_update(plugin) -> dict:
    """把选中的会话统一改绑到目标人格，不用逐群发 /persona 命令。

    两处 storage 一起写：
    1. ``conversation_manager.update_conversation(..., persona_id=)`` —— 核心同时写
       config override（真正生效的人格）和 conversation.persona_id（旧字段）；
    2. ``session_service_config.persona_id`` —— umo 级强制人格，插件人格解析的
       第一优先级，不清掉会继续把好感记到旧角色。
    """
    body = await _payload()
    umos = body.get("umos") or []
    target = str(body.get("persona_id") or "").strip()
    if not isinstance(umos, list) or not umos:
        return err("请先勾选要改绑的会话")
    if len(umos) > 200:
        return err("一次最多处理 200 个会话，请分批操作")
    if not target:
        return err("缺少目标人格")

    manager = getattr(plugin.context, "persona_manager", None)
    alive: set[str] = set()
    for item in getattr(manager, "personas_v3", []) or []:
        try:
            name = (
                str(item.get("name") or "").strip()
                if hasattr(item, "get")
                else str(getattr(item, "name", "") or "").strip()
            )
            if name:
                alive.add(name)
        except Exception:
            continue
    if target != personas.NONE_PERSONA and target not in alive:
        return err(f"人格「{target}」在 AstrBot 里不存在")

    conv_mgr = getattr(plugin.context, "conversation_manager", None)
    if conv_mgr is None:
        return err("拿不到 AstrBot 会话管理器，无法改绑")

    from astrbot.api import sp

    updated = 0
    errors: list[str] = []
    for raw in umos:
        umo = str(raw or "").strip()
        if not umo:
            continue
        try:
            cid = await conv_mgr.get_curr_conversation_id(umo)
            await conv_mgr.update_conversation(umo, cid, persona_id=target)
            cfg = await sp.session_get(umo, "session_service_config", {}) or {}
            if isinstance(cfg, dict) and str(cfg.get("persona_id") or "").strip() != target:
                cfg = dict(cfg)
                cfg["persona_id"] = target
                await sp.session_put(umo, "session_service_config", cfg)
            updated += 1
        except Exception as exc:
            errors.append(f"{umo}: {type(exc).__name__}: {exc}")
    return ok({
        "updated": updated,
        "failed": len(errors),
        "errors": errors,
        "persona_id": target,
    })


async def h_roles(plugin) -> dict:
    _sync_personas(plugin)
    roles = plugin.store.list_roles()
    if not roles:
        # 兜底：万一 initialize 没跑到（或人格列表为空），至少给一个可选的默认角色，
        # 否则控制台顶部「暂无角色」，迁移页也选不到导入目标。
        plugin.store.ensure_role("default", "默认人格")
        roles = plugin.store.list_roles()
    bound = await _bound_personas(plugin)
    mapping = plugin.store.role_personas()
    detail = await _current_default(plugin)
    default_pid = detail["persona_id"]
    default_role = _default_role(plugin, default_pid)
    role_sessions: dict[str, int] = {}
    for item in mapping:
        hits = bound.get(item["persona_id"], 0)
        if hits:
            role_sessions[item["role_id"]] = role_sessions.get(item["role_id"], 0) + hits
    for role in roles:
        sessions = role_sessions.get(role["role_id"], 0)
        users = int(role.get("users") or 0)
        role["bound_sessions"] = sessions
        role["is_default"] = role["role_id"] == default_role
        # 使用中 = 有会话绑定 / 已有分数记录 / 就是当前全局默认人格。
        # 第三项是关键：走全局默认的那些会话前两级绑定都是空的，只统计绑定
        # 永远看不到「刚改的默认人格」，旧角色反而因历史分数一直挂着「使用中」。
        role["in_use"] = sessions > 0 or users > 0 or role["is_default"]
    return ok({
        "items": roles,
        "total": len(roles),
        "default_persona": default_pid,
        "default_persona_source": detail["source"],
        "default_persona_probes": detail.get("probes") or [],
    })


async def h_overview(plugin) -> dict:
    role = await _resolve_role(plugin, _q("role"))
    days = _qi("days", 30, 1, 180)
    data = plugin.store.overview(role, plugin._rules(), days=days)
    data["role_name"] = next(
        (item["display_name"] for item in plugin.store.list_roles() if item["role_id"] == role),
        role,
    )
    return ok(data)


async def h_users(plugin) -> dict:
    role = await _resolve_role(plugin, _q("role"))
    data = plugin.store.list_users(
        role,
        plugin._rules(),
        q=_q("q"),
        stage=_q("stage"),
        sort=_q("sort", "score"),
        page=_qi("page", 1, 1, 100000),
        size=_qi("size", 50, 1, 200),
    )
    data["role_id"] = role
    data["missing_names"] = len(plugin.store.users_without_name(1000))
    # 签到列（角色内口径）：与主分数对应，只统计该角色内的签到贡献
    rows = data.get("rows") or []
    if rows:
        summaries = plugin.store.user_source_summaries(
            source=checkin_sync.SOURCE, user_ids=[r["user_id"] for r in rows], role_id=role
        )
        for row in rows:
            summary = summaries.get(row["user_id"]) or {}
            row["checkin_score"] = summary.get("score", 0.0)
            row["checkin_days"] = summary.get("days", 0)
        # 星尘列（v0.13.3）：抽签同步 + 送礼合计，口径同主分数
        sd = plugin.store.user_source_summaries(
            source=stardust_sync.SOURCE, user_ids=[r["user_id"] for r in rows], role_id=role
        )
        for row in rows:
            summary = sd.get(row["user_id"]) or {}
            row["stardust_score"] = summary.get("score", 0.0)
            row["stardust_days"] = summary.get("days", 0)
    return ok(data)


async def h_user(plugin) -> dict:
    role = await _resolve_role(plugin, _q("role"))
    user_id = _q("id")
    if not user_id:
        return err("缺少 id")
    data = plugin.store.user_detail(
        role, user_id, plugin._rules(), days=_qi("days", 30, 1, 180)
    )
    data["role_id"] = role
    data["checkin"] = await plugin._checkin_view(role, user_id)
    data["stardust"] = await plugin._stardust_view(role, user_id)
    return ok(data)


async def h_groups(plugin) -> dict:
    role = await _resolve_role(plugin, _q("role"))
    rows = plugin.store.group_rows(role, plugin._rules())
    return ok(
        {
            "items": rows,
            "total": len(rows),
            "role_id": role,
            "missing_names": len(plugin.store.groups_without_name(500)),
        }
    )


async def h_group(plugin) -> dict:
    role = await _resolve_role(plugin, _q("role"))
    group_id = _q("id")
    if not group_id:
        return err("缺少 id")
    data = plugin.store.group_detail(role, group_id, plugin._rules())
    data["role_id"] = role
    return ok(data)


async def h_rank(plugin) -> dict:
    role = await _resolve_role(plugin, _q("role"))
    limit = _qi("limit", 20, 1, 200)
    rows = plugin.store.ranking(role, plugin._rules(), limit=limit)
    return ok({"items": rows, "role_id": role, "limit": limit})


async def h_audit(plugin) -> dict:
    return ok(plugin.store.audit_rows(page=_qi("page", 1, 1, 100000), size=_qi("size", 50, 1, 200)))


async def h_config(plugin) -> dict:
    schema = _load_schema()
    cfg = getattr(plugin, "config", None) or {}
    items: dict[str, Any] = {}
    for entry in _flatten(schema):
        key = entry["key"]
        spec = entry["spec"]
        default = spec.get("default")
        items[key] = _get_nested(cfg, key, default)
    return ok({"items": items, "schema": schema, "flat": _flatten(schema)})


async def h_conflicts(plugin) -> dict:
    """检查其它插件是否仍在管好感度/情绪（只提示，不干预）。"""
    items: list[dict] = []
    checks = {
        "astrbot_plugin_self_learning": [
            ("enable_affection_system", "仍在计分好感度"),
            ("include_affection_info", "仍在把好感度注入 prompt"),
            ("enable_emotion_learning_gate", "情绪学习闸门仍在读旧数据"),
            ("enable_startup_random_mood", "仍会随机写 bot_mood"),
            ("enable_daily_mood", "每日心情任务仍开启"),
        ],
    }
    for plugin_name, keys in checks.items():
        try:
            star = plugin.context.get_registered_star(plugin_name)
        except Exception:
            star = None
        if not star or not getattr(star, "activated", False):
            continue
        conf = getattr(star, "config", None) or {}
        for key, note in keys:
            if not isinstance(conf, dict) or key not in conf:
                continue
            value = conf.get(key)
            items.append(
                {
                    "plugin": plugin_name,
                    "key": key,
                    "value": value,
                    "note": note,
                    "level": "warn" if value else "ok",
                }
            )
    return ok({"items": items, "checked_at": int(time.time())})


# ---------------------------------------------------------------------- 写入
async def h_score(plugin) -> dict:
    body = await _payload()
    role = await _resolve_role(plugin, str(body.get("role") or ""))
    user_id = str(body.get("id") or "").strip()
    if not user_id:
        return err("缺少 id")
    try:
        value = float(body.get("value"))
    except (TypeError, ValueError):
        return err("value 必须是数字")
    mode = str(body.get("mode") or "delta").lower()
    rules = plugin._rules()
    snapshot = plugin.store.snapshot(role, user_id, rules)
    before = float(snapshot.get("score") or 0)
    delta = value if mode == "delta" else value - before
    if not delta:
        return ok({"changed": 0, "snapshot": snapshot})
    result = plugin.store.apply_event(
        role_id=role,
        user_id=user_id,
        code="manual.adjust",
        delta=delta,
        source="manual",
        rules=rules,
        operator=str(body.get("operator") or "dashboard"),
        evidence=str(body.get("reason") or ""),
        display_name=str(body.get("name") or ""),
    )
    return ok({"changed": round(delta, 1), "snapshot": result})


async def h_reset(plugin) -> dict:
    body = await _payload()
    role = await _resolve_role(plugin, str(body.get("role") or ""))
    user_id = str(body.get("id") or "").strip()
    if not user_id:
        return err("缺少 id")
    result = plugin.store.reset_user(
        role,
        user_id,
        plugin._rules(),
        operator=str(body.get("operator") or "dashboard"),
        reason=str(body.get("reason") or ""),
    )
    return ok(result)


async def h_set_config(plugin) -> dict:
    body = await _payload()
    items = body.get("items")
    if not isinstance(items, dict) or not items:
        return err("没有要写入的配置项")
    schema = _load_schema()
    spec_map = {entry["key"]: entry["spec"] for entry in _flatten(schema)}
    cfg = getattr(plugin, "config", None)
    if cfg is None or not hasattr(cfg, "__setitem__"):
        return err("插件配置不可写")
    changed: list[str] = []
    for key, raw in items.items():
        spec = spec_map.get(key)
        if spec is None:
            continue
        try:
            value = _coerce(spec, raw)
        except Exception as exc:
            return err(f"{key} 取值非法: {exc}")
        _set_nested(cfg, key, value)
        changed.append(key)
    if not changed:
        return err("没有可写入的配置项（键名不在 _conf_schema.json 中）")
    try:
        if hasattr(cfg, "save_config"):
            cfg.save_config()
    except Exception as exc:
        logger.warning(f"[moe_affinity] save_config 失败: {exc}")
        return err(f"配置已改内存但落盘失败: {exc}")
    return ok({"changed": changed})


async def h_mood(plugin) -> dict:
    role = await _resolve_role(plugin, _q("role"))
    return ok(plugin._mood_view(role))


async def h_rules(plugin) -> dict:
    """当前生效的规则说明（数值全部取自实时配置，改配置后这页会同步）。"""
    return ok(
        rules_info.build(
            rules=plugin._rules(),
            scoring_cfg=plugin._scoring(),
            mood_cfg=plugin._mood_cfg(),
            stages=list(store.STAGE_TABLE),
            version=plugin.plugin_version,
        )
    )


async def h_roles_personas(plugin) -> dict:
    """角色 ↔ 人格映射，并标出哪个人格已经从 AstrBot 里删掉。"""
    _sync_personas(plugin)
    mapping = {item["persona_id"]: item["role_id"] for item in plugin.store.role_personas()}
    alive: set[str] = set()
    try:
        manager = getattr(plugin.context, "persona_manager", None)
        for persona in getattr(manager, "personas_v3", []) or []:
            name = str(persona.get("name") or "")
            if name:
                alive.add(name)
    except Exception:
        pass
    roles = {item["role_id"]: item for item in plugin.store.list_roles()}
    bound = await _bound_personas(plugin)
    detail = await _current_default(plugin)
    default_pid = detail["persona_id"]
    items = []
    for persona_id, role_id in mapping.items():
        role = roles.get(role_id) or {}
        users = int(role.get("users") or 0)
        sessions = int(bound.get(persona_id, 0))
        is_default = persona_id == default_pid
        # [%None] 是 AstrBot「该会话明确不使用人格」的哨兵值，从来不在
        # personas_v3 里。按人名册判存在性会把它误标成「已移除」。
        is_none = persona_id == personas.NONE_PERSONA
        items.append(
            {
                "persona_id": persona_id,
                "role_id": role_id,
                "role_name": role.get("display_name") or role_id,
                "persona_kind": "none" if is_none else "persona",
                "persona_exists": is_none or persona_id in alive,
                "is_default": is_default,
                "in_use": sessions > 0 or users > 0 or is_default,
                "users": users,
                "bound_sessions": sessions,
                "last_active_at": int(role.get("last_active_at") or 0),
            }
        )
    return ok({
        "items": items,
        "alive": sorted(alive),
        "default_persona": default_pid,
        "default_persona_source": detail["source"],
        "default_persona_probes": detail.get("probes") or [],
    })


async def h_role_alias(plugin) -> dict:
    """给人格/角色设置别名：控制台与指令都优先展示别名。"""
    body = await _payload()
    role_id = str(body.get("role_id") or "").strip()
    alias = str(body.get("alias") or "").strip()
    if not role_id:
        return err("缺少 role_id")
    if not plugin.store.set_role_alias(role_id, alias):
        return err("角色不存在")
    return ok({"role_id": role_id, "alias": alias})


async def h_role_rename(plugin) -> dict:
    body = await _payload()
    role_id = str(body.get("role_id") or "").strip()
    name = str(body.get("name") or "").strip()
    if not role_id or not name:
        return err("缺少 role_id 或 name")
    if not plugin.store.rename_role(role_id, name):
        return err("角色不存在")
    return ok({"role_id": role_id, "name": name})


async def h_role_merge(plugin) -> dict:
    body = await _payload()
    target = str(body.get("target") or "").strip()
    source = str(body.get("source") or "").strip()
    if not target or not source:
        return err("缺少 target 或 source")
    if target == source:
        return err("不能把角色并到自己身上")
    result = plugin.store.merge_roles(target, source, strategy="max")
    return ok(result)


def _legacy_db_path(plugin, explicit: str | None = None) -> Path | None:
    """定位自我学习插件的老库；优先用它的配置 messages_db_path。"""
    if explicit:
        path = Path(explicit).expanduser()
        return path if path.is_file() else None
    try:
        star = plugin.context.get_registered_star("astrbot_plugin_self_learning")
        conf = getattr(star, "config", None) if star else None
        if isinstance(conf, dict):
            configured = str(conf.get("messages_db_path") or "").strip()
            if configured:
                path = Path(configured).expanduser()
                if path.is_file():
                    return path
    except Exception:
        pass
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path
    except Exception:
        return None
    base = Path(get_astrbot_data_path()) / "plugin_data"
    return migrate_self_learning.resolve_db_path(None, base / "astrbot_plugin_self_learning")


async def h_migrate_preview(plugin) -> dict:
    path = _legacy_db_path(plugin, _q("path"))
    role = await _resolve_role(plugin, _q("role"))
    if path is None:
        return ok(
            {
                "exists": False,
                "db_path": "",
                "items": [],
                "totals": {"users": 0, "pending": 0, "imported": 0},
                "message": "没找到自我学习插件的 messages.db，可在下方手动填写路径。",
            }
        )
    try:
        legacy = migrate_self_learning.read_legacy(path)
    except Exception as exc:
        return ok(
            {
                "exists": True,
                "db_path": str(path),
                "items": [],
                "totals": {"users": 0, "pending": 0, "imported": 0},
                "message": f"读取失败：{exc}（若它用的是 MySQL 而不是 SQLite，则不支持自动迁移）",
            }
        )
    plan = migrate_self_learning.build_plan(legacy)
    # 幂等键按角色隔离：同一个人可以分别导入到每个角色
    imported = plugin.store.imported_user_ids(migrate_self_learning.role_prefix(role))
    # 兼容旧版全局键，避免升级后把已导入的角色重新导一遍导致分数翻倍
    imported |= plugin.store.legacy_imported_user_ids(role)
    for item in plan:
        item["imported"] = item["user_id"] in imported
    pending = sum(1 for item in plan if not item["imported"])
    return ok(
        {
            "exists": True,
            "db_path": str(path),
            "role_id": role,
            "items": plan,
            "totals": {"users": len(plan), "pending": pending, "imported": len(plan) - pending},
            "message": "",
        }
    )


async def h_migrate_apply(plugin) -> dict:
    body = await _payload()
    path = _legacy_db_path(plugin, str(body.get("path") or "") or None)
    if path is None:
        return err("没找到老库文件")
    role = await _resolve_role(plugin, str(body.get("role") or ""))
    wanted = body.get("user_ids")
    wanted_set = {str(item) for item in wanted} if isinstance(wanted, list) else None
    try:
        legacy = migrate_self_learning.read_legacy(path)
    except Exception as exc:
        return err(f"读取老库失败: {exc}")
    plan = migrate_self_learning.build_plan(legacy)
    imported_ids = plugin.store.imported_user_ids(migrate_self_learning.role_prefix(role))
    imported_ids |= plugin.store.legacy_imported_user_ids(role)
    imported = skipped = 0
    errors: list[str] = []
    for item in plan:
        user_id = item["user_id"]
        if wanted_set is not None and user_id not in wanted_set:
            continue
        if user_id in imported_ids:
            skipped += 1
            continue
        if item["target_score"] <= 0:
            skipped += 1
            continue
        try:
            plugin.store.apply_event(
                role_id=role,
                user_id=user_id,
                code=migrate_self_learning.CODE,
                delta=float(item["target_score"]),
                source=migrate_self_learning.SOURCE,
                rules=plugin._rules(),
                evidence=migrate_self_learning.evidence_json(item),
                dedupe_key=migrate_self_learning.dedupe_key(role, user_id),
                operator="migrate",
                first_seen_at=item.get("first_at") or None,
            )
            imported += 1
        except Exception as exc:
            errors.append(f"{user_id}: {exc}")
    mood_cleared = 0
    if bool(body.get("clear_mood")):
        try:
            mood_cleared = migrate_self_learning.clear_active_mood(path)
        except Exception as exc:
            errors.append(f"清理心情失败: {exc}")
    return ok(
        {
            "imported": imported,
            "skipped": skipped,
            "errors": errors,
            "mood_cleared": mood_cleared,
            "role_id": role,
        }
    )


async def h_set_first_seen(plugin) -> dict:
    """手动设置某个用户的认识时间。

    给「自动渠道都拿不到」的情况兜底：成为好友的时间 OneBot 协议不暴露，
    纯私聊用户也没有入群时间可查——只能人工指定。允许任意方向调整（显式人工意图）。
    """
    body = await _payload()
    role = await _resolve_role(plugin, str(body.get("role") or ""))
    user_id = str(body.get("id") or "").strip()
    if not user_id:
        return err("缺少 id")
    try:
        stamp = int(float(body.get("stamp")))
    except (TypeError, ValueError):
        return err("stamp 必须是秒级时间戳")
    if stamp <= 0:
        return err("stamp 必须是正数")
    if not plugin.store.set_first_seen(role, user_id, stamp):
        return err("该用户还没有好感度记录，无法设置认识时间")
    return ok({"role_id": role, "user_id": user_id, "first_seen_at": stamp})


async def h_checkin_status(plugin) -> dict:
    """签到同步状态卡：对方库概况 + 本插件已导入量。"""
    cfg = plugin._checkin_cfg()
    info = checkin_sync.describe(plugin._checkin_db_path())
    info["enabled"] = cfg["enabled"]
    info["scale"] = cfg["scale"]
    info["imported"] = plugin.store.user_source_total(source=checkin_sync.SOURCE)
    return ok(info)


async def h_checkin_sync(plugin) -> dict:
    """手动触发签到同步：full=True 导入全部历史，否则只同步最近两天（幂等）。"""
    body = await _payload()
    full = bool(body.get("full"))
    path = plugin._checkin_db_path()
    if path is None:
        return err("没找到签到插件的 checkin.sqlite3（未安装？或可在配置里手动指定路径）")
    cfg = plugin._checkin_cfg()
    fn = checkin_sync.sync_full if full else checkin_sync.sync_recent
    stats = await asyncio.to_thread(
        fn, plugin.store, path, scale=cfg["scale"], rules=plugin._rules()
    )
    return ok(stats)


async def h_stardust_status(plugin) -> dict:
    """星尘同步状态卡（v0.13.3）：对方库概况 + 本插件已导入量，镜像签到状态卡。"""
    cfg = plugin._stardust_cfg()
    info = stardust_sync.describe(plugin._stardust_db_path())
    info["enabled"] = cfg["enabled"]
    info["scale"] = cfg["scale"]
    info["imported"] = plugin.store.user_source_total(source=stardust_sync.SOURCE)
    return ok(info)


async def h_stardust_sync(plugin) -> dict:
    """手动触发星尘同步：full=True 导入全部历史，否则只同步最近两天（幂等）。"""
    body = await _payload()
    full = bool(body.get("full"))
    path = plugin._stardust_db_path()
    if path is None:
        return err("没找到萌萌星语的 star_whisper.db（未安装？或可在配置里手动指定路径）")
    cfg = plugin._stardust_cfg()
    fn = stardust_sync.sync_full if full else stardust_sync.sync_recent
    stats = await asyncio.to_thread(
        fn, plugin.store, path, scale=cfg["scale"], rules=plugin._rules()
    )
    return ok(stats)


def _aiocqhttp_platforms(plugin) -> list:
    try:
        insts = plugin.context.platform_manager.platform_insts
    except Exception:
        return []
    out = []
    for inst in insts or []:
        try:
            if getattr(inst.meta(), "name", "") == "aiocqhttp":
                out.append(inst)
        except Exception:
            continue
    return out


async def h_migrate_repair(plugin) -> dict:
    """回填「认识时间」：用老库的 created_at 把已导入用户的 first_seen_at 往早修。

    只提前、不推后，也不动分数与流水——纯粹修展示层的「认识 N 天」。
    """
    body = await _payload()
    path = _legacy_db_path(plugin, str(body.get("path") or "") or None)
    if path is None:
        return err("没找到老库文件")
    role = await _resolve_role(plugin, str(body.get("role") or ""))
    try:
        legacy = migrate_self_learning.read_legacy(path)
    except Exception as exc:
        return err(f"读取老库失败: {exc}")
    plan = migrate_self_learning.build_plan(legacy)
    mapping = {
        item["user_id"]: int(item["first_at"])
        for item in plan
        if int(item.get("first_at") or 0) > 0
    }
    repaired = plugin.store.repair_first_seen(role, mapping)
    return ok(
        {
            "role_id": role,
            "candidates": len(mapping),
            "repaired": repaired,
            "message": "没有可回填的时间" if not mapping else "",
        }
    )


async def h_sync(plugin) -> dict:
    """从 OneBot 拉好友/群列表（可选群成员）补昵称与群名。"""
    body = await _payload()
    with_members = bool(body.get("members"))
    platforms = _aiocqhttp_platforms(plugin)
    if not platforms:
        return err("未找到 aiocqhttp 平台实例（请先启用一个 OneBot 适配器）")

    users: dict[str, str] = {}
    groups: dict[str, str] = {}
    errors: list[str] = []
    member_failed = 0
    # 认识时间校准用：每个群的成员入群时间 + bot 自己在该群的入群时间。
    # 「认识」的合理估计是 max(用户入群, bot 入群)——两者都在群里才谈得上认识。
    member_join: dict[str, dict[str, int]] = {}
    bot_joins: dict[str, int] = {}

    # 库里还没有昵称的人 / 还没有名字的群：好友列表和群列表都不一定有它们
    # （群成员通常不是好友），所以要单独用 get_stranger_info / get_group_info 兜底。
    missing_users = plugin.store.users_without_name(200)
    missing_groups = plugin.store.groups_without_name(100)

    for inst in platforms:
        try:
            bot = inst.get_client()
        except Exception as exc:
            errors.append(f"获取协议端客户端失败: {exc}")
            continue

        bot_id = ""
        try:
            login = await bot.call_action("get_login_info")
            bot_id = str((login or {}).get("user_id") or "")
        except Exception as exc:
            logger.debug(f"[moe_affinity] 获取登录号失败（入群时间校准降级）: {exc}")

        try:
            friends = await bot.call_action("get_friend_list")
            for friend in friends or []:
                uid = str(friend.get("user_id") or "")
                name = str(friend.get("remark") or friend.get("nickname") or "").strip()
                if uid and name:
                    users[uid] = name
        except Exception as exc:
            errors.append(f"好友列表拉取失败: {exc}")

        try:
            group_list = await bot.call_action("get_group_list")
            for group in group_list or []:
                gid = str(group.get("group_id") or "")
                if gid:
                    groups[gid] = str(group.get("group_name") or "")
        except Exception as exc:
            errors.append(f"群列表拉取失败: {exc}")

        if with_members:
            for gid in list(groups):
                try:
                    members = await bot.call_action("get_group_member_list", group_id=int(gid))
                except Exception:
                    member_failed += 1
                    continue
                bot_join = 0
                for member in members or []:
                    uid = str(member.get("user_id") or "")
                    name = str(member.get("card") or member.get("nickname") or "").strip()
                    # 群名片优先，但好友备注已经有名字时不覆盖
                    if uid and name and uid not in users:
                        users[uid] = name
                    join = int(member.get("join_time") or 0)
                    if not join:
                        continue
                    if bot_id and uid == bot_id:
                        bot_join = join
                        continue
                    member_join.setdefault(gid, {})[uid] = join
                if bot_join:
                    bot_joins[gid] = bot_join

        # 兜底 1：按 QQ 号查昵称（群成员不是好友时靠这个）
        stranger_failed = 0
        for uid in missing_users:
            if uid in users:
                continue
            try:
                info = await bot.call_action("get_stranger_info", user_id=int(uid))
            except Exception:
                stranger_failed += 1
                continue
            name = str((info or {}).get("nickname") or "").strip()
            if name:
                users[uid] = name
        if stranger_failed:
            errors.append(f"{stranger_failed} 个 QQ 号查询昵称失败（可能已注销或隐私设置）")

        # 兜底 2：按群号查群名（bot 已退群时 get_group_list 里没有它）
        group_failed = 0
        for gid in missing_groups:
            if gid in groups:
                continue
            try:
                info = await bot.call_action("get_group_info", group_id=int(gid))
            except Exception:
                group_failed += 1
                continue
            name = str((info or {}).get("group_name") or "").strip()
            if name:
                groups[gid] = name
        if group_failed:
            errors.append(f"{group_failed} 个群查询群名失败（bot 可能已退群）")

    if member_failed:
        errors.append(f"{member_failed} 个群的成员列表拉取失败")

    # 认识时间校准：入群时间是关于「这个人」的事实，与角色无关，所以跨全部角色回填；
    # 只提前、不推后，还没有建档的人自然匹配不到行（等于跳过）。
    calibrated = 0
    if with_members and member_join:
        candidates: dict[str, int] = {}
        for gid, joins in member_join.items():
            bot_join = int(bot_joins.get(gid) or 0)
            for uid, join in joins.items():
                met = max(int(join), bot_join)
                if met <= 0:
                    continue
                if uid not in candidates or met < candidates[uid]:
                    candidates[uid] = met
        if candidates:
            try:
                calibrated = plugin.store.repair_first_seen_all(candidates)
            except Exception as exc:
                errors.append(f"认识时间校准失败: {exc}")

    renamed = plugin.store.upsert_user_names(users)
    group_count = plugin.store.upsert_groups(groups)
    return ok(
        {
            "ok": bool(users or groups),
            "users": len(users),
            "groups": group_count,
            "renamed": renamed,
            "members": with_members,
            "calibrated": calibrated,
            "errors": errors,
        }
    )


AVATAR_URLS = {
    "user": "https://q1.qlogo.cn/g?b=qq&nk={id}&s=100",
    "group": "https://p.qlogo.cn/gh/{id}/{id}/100",
}


async def _fetch_avatars(keys: list[str]) -> dict[str, str]:
    """按 key 抓头像并转成 data URI（前端 <img> 直接用，不依赖外部域名可达）。"""
    try:
        import aiohttp
    except Exception as exc:  # pragma: no cover - 运行期依赖
        logger.warning(f"[moe_affinity] aiohttp 不可用，头像功能关闭: {exc}")
        return {}
    import base64

    out: dict[str, str] = {}
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for key in keys:
                kind, _, ident = key.partition(":")
                template = AVATAR_URLS.get(kind)
                if not template or not ident:
                    continue
                try:
                    async with session.get(template.format(id=ident)) as resp:
                        if resp.status != 200:
                            continue
                        raw = await resp.read()
                        if not raw:
                            continue
                        ctype = resp.headers.get("Content-Type") or "image/jpeg"
                        out[key] = f"data:{ctype};base64,{base64.b64encode(raw).decode('ascii')}"
                except Exception:
                    continue
    except Exception as exc:
        logger.debug(f"[moe_affinity] 头像抓取失败: {exc}")
    return out


async def h_avatars(plugin) -> dict:
    kind = _q("type", "user")
    if kind not in AVATAR_URLS:
        kind = "user"
    ids = [item.strip() for item in _q("ids").split(",") if item.strip()][:100]
    if not ids:
        return ok({"items": {}, "got": 0, "total": 0})
    keys = [f"{kind}:{ident}" for ident in ids]
    cached = {} if _qb("force") else plugin.store.get_avatars(keys)
    missing = [key for key in keys if key not in cached]
    if missing:
        fetched = await _fetch_avatars(missing)
        if fetched:
            plugin.store.put_avatars(fetched)
            cached.update(fetched)
    return ok(
        {
            "items": {key.split(":", 1)[1]: value for key, value in cached.items()},
            "got": len(cached),
            "total": len(keys),
        }
    )


# ---------------------------------------------------------------------- 注册
def _bind(plugin, fn: Callable[[Any], Awaitable[dict]]) -> Callable[[], Awaitable[dict]]:
    async def handler() -> dict:
        try:
            return await fn(plugin)
        except Exception as exc:  # 任何异常都转成信封，避免前端只看到 500
            logger.exception(f"[moe_affinity] {fn.__name__} 处理异常")
            return err(f"{fn.__name__} 失败: {exc}")

    handler.__name__ = f"moe_affinity_{fn.__name__}"
    return handler


def register_apis(plugin) -> None:
    routes: list[tuple[str, Callable[[Any], Awaitable[dict]], list[str]]] = [
        ("/ping", h_ping, ["GET"]),
        ("/roles", h_roles, ["GET"]),
        ("/mood", h_mood, ["GET"]),
        ("/rules", h_rules, ["GET"]),
        ("/roles/personas", h_roles_personas, ["GET"]),
        ("/roles/bindings", h_role_bindings, ["GET"]),
        ("/roles/bindings/update", h_role_bindings_update, ["POST"]),
        ("/roles/alias", h_role_alias, ["POST"]),
        ("/roles/rename", h_role_rename, ["POST"]),
        ("/roles/merge", h_role_merge, ["POST"]),
        ("/migrate/preview", h_migrate_preview, ["GET"]),
        ("/migrate/apply", h_migrate_apply, ["POST"]),
        ("/migrate/repair", h_migrate_repair, ["POST"]),
        ("/overview", h_overview, ["GET"]),
        ("/users", h_users, ["GET"]),
        ("/user", h_user, ["GET"]),
        ("/groups", h_groups, ["GET"]),
        ("/group", h_group, ["GET"]),
        ("/sync", h_sync, ["POST"]),
        ("/checkin/status", h_checkin_status, ["GET"]),
        ("/checkin/sync", h_checkin_sync, ["POST"]),
        ("/stardust/status", h_stardust_status, ["GET"]),
        ("/stardust/sync", h_stardust_sync, ["POST"]),
        ("/avatars", h_avatars, ["GET"]),
        ("/rank", h_rank, ["GET"]),
        ("/audit", h_audit, ["GET"]),
        ("/config", h_config, ["GET"]),
        ("/config", h_set_config, ["POST"]),
        ("/score", h_score, ["POST"]),
        ("/reset", h_reset, ["POST"]),
        ("/user/first_seen", h_set_first_seen, ["POST"]),
        ("/conflicts", h_conflicts, ["GET"]),
    ]
    for path, fn, methods in routes:
        plugin.context.register_web_api(
            f"{ROUTE_PREFIX}{path}",
            _bind(plugin, fn),
            methods,
            f"MoeAffinity {path}",
        )
    logger.info(f"[moe_affinity] 已注册 {len(routes)} 条控制台路由（前缀 {ROUTE_PREFIX}）")
