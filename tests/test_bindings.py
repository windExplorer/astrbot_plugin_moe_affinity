"""会话人格绑定功能自检（脚本式，直接 python tests/test_bindings.py）。

验证：
1. 后端两个新路由已注册；
2. `_binding_rows` 读两处 storage 并合并、补角色名、标记系统值；
3. `h_role_bindings_update` 同时写 config override 与 umo 级覆盖，逐个统计成功/失败；
4. 前端接线：api.ts 暴露函数、RolesView 调用并按勾选数禁用按钮。

用 AST 抠出纯函数再 exec —— 本机没有 astrbot 运行时，不 import 整个模块。
"""

import ast
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILED.append(name)


def load_functions(path: Path, names: list[str], glb: dict):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), glb)


def fake_await(*args, **kwargs):
    async def _coro():
        return None
    return _coro()


# ---------------------------------------------------------------- 路由注册
print("[routes]")
api_src = (ROOT / "webui_api.py").read_text(encoding="utf-8")
check("GET /roles/bindings 已注册", '("/roles/bindings", h_role_bindings, ["GET"])' in api_src)
check(
    "POST /roles/bindings/update 已注册",
    '("/roles/bindings/update", h_role_bindings_update, ["POST"])' in api_src,
)

# ---------------------------------------------------------------- _binding_rows
print("[_binding_rows]")


class FakeConv:
    def __init__(self, umo, persona_id, title, cid):
        self.user_id = umo
        self.persona_id = persona_id
        self.title = title
        self.cid = cid


class FakePref:
    def __init__(self, scope_id, persona_id):
        self.scope_id = scope_id
        self.value = {"val": {"persona_id": persona_id}}


class FakeStore:
    def role_of_persona(self, pid):
        return {"小叽V5": "role-v5", "[%None]": "role-none"}.get(pid)

    def role_alias(self, rid):
        return {"role-v5": "小叽", "role-none": "无自定义人格"}.get(rid, "")


class FakeConvMgr:
    async def get_conversations(self):
        return [
            FakeConv("qq:GroupMessage:111", "[%None]", "新对话(befd)", "cid-1"),
            FakeConv("qq:GroupMessage:222", "小叽V4", "新对话(d384)", "cid-2"),
            FakeConv("qq:GroupMessage:333", "", "走默认", "cid-3"),
        ]


class FakeSP:
    async def session_get(self, scope, key):
        return [
            FakePref("qq:GroupMessage:111", "[%None]"),
            FakePref("qq:GroupMessage:444", "小叽V4"),
        ]


glb = {"logger": SimpleNamespace(debug=lambda *a, **k: None), "personas": SimpleNamespace(NONE_PERSONA="[%None]")}
load_functions(ROOT / "webui_api.py", ["_binding_rows"], glb)

# 注入假的 astrbot.api.sp 模块
import types

fake_astrbot = types.ModuleType("astrbot")
fake_api = types.ModuleType("astrbot.api")
fake_api.sp = FakeSP()
fake_astrbot.api = fake_api
sys.modules.setdefault("astrbot", fake_astrbot)
sys.modules.setdefault("astrbot.api", fake_api)

plugin = SimpleNamespace(
    context=SimpleNamespace(conversation_manager=FakeConvMgr()),
    store=FakeStore(),
)


async def run_binding_rows():
    return await glb["_binding_rows"](plugin)


import asyncio

rows = asyncio.run(run_binding_rows())
check("列出 3 个显式绑定会话（空 persona 的不列）", len(rows) == 3, str(rows))
by_umo = {r["umo"]: r for r in rows}
check(
    "conversation + 会话级覆盖合并为 both",
    by_umo["qq:GroupMessage:111"]["source"] == "both",
    str(by_umo.get("qq:GroupMessage:111")),
)
check(
    "只写会话级覆盖的会话被单列",
    by_umo["qq:GroupMessage:444"]["source"] == "session_config",
    str(by_umo.get("qq:GroupMessage:444")),
)
check(
    "系统值正确标记",
    by_umo["qq:GroupMessage:111"]["is_system"] is True,
    str(by_umo.get("qq:GroupMessage:111")),
)
check(
    "角色名回填",
    by_umo["qq:GroupMessage:111"]["role_name"] == "无自定义人格",
    str(by_umo.get("qq:GroupMessage:111")),
)

# ---------------------------------------------------------------- h_role_bindings_update
print("[h_role_bindings_update]")

writes = []


class FakeConvMgrWrite:
    async def get_curr_conversation_id(self, umo):
        return "cid-" + umo[-3:]

    async def update_conversation(self, umo, cid, persona_id):
        writes.append(("conversation", umo, cid, persona_id))


class FakeSPWrite:
    def __init__(self):
        self.store = {
            "qq:GroupMessage:111": {"val": {"persona_id": "[%None]"}},
            "qq:GroupMessage:222": {"val": {"persona_id": "小叽V4"}},
        }

    async def session_get(self, umo, key, default=None):
        return self.store.get(umo, default or {})

    async def session_put(self, umo, key, value):
        writes.append(("session_config", umo, key, value))


fake_api.sp = FakeSPWrite()
glb2 = {"logger": SimpleNamespace(debug=lambda *a, **k: None), "personas": SimpleNamespace(NONE_PERSONA="[%None]")}
load_functions(ROOT / "webui_api.py", ["h_role_bindings_update"], glb2)
glb2["_payload"] = lambda: fake_await()
glb2["err"] = lambda msg: {"status": "error", "message": msg}
glb2["ok"] = lambda data=None: {"status": "ok", "data": data}

body = {"umos": ["qq:GroupMessage:111", "qq:GroupMessage:222"], "persona_id": "小叽V5"}
glb2["_payload"] = lambda: _return(body)


async def _return(value):
    return value


async def run_update():
    return await glb2["h_role_bindings_update"](plugin_write)


plugin_write = SimpleNamespace(
    context=SimpleNamespace(
        conversation_manager=FakeConvMgrWrite(),
        persona_manager=SimpleNamespace(
            personas_v3=[{"name": "小叽V5"}, {"name": "小叽V4"}]
        ),
    ),
)

# 重新定义使 _return 可见
exec(compile("async def _return(v):\n    return v\n", "<tmp>", "exec"), glb2)
glb2["_payload"] = lambda: glb2["_return"](body)

result = asyncio.run(run_update())
check("改绑返回 status=ok", result["status"] == "ok", str(result))
check("成功数 = 2", result["data"]["updated"] == 2, str(result))
check(
    "两处 storage 都写了（每个 umo 各 2 条）",
    len([w for w in writes if w[0] == "conversation"]) == 2
    and len([w for w in writes if w[0] == "session_config"]) == 2,
    str(writes),
)
check(
    "写入的人格为目标值",
    all(w[3] == "小叽V5" for w in writes if w[0] == "conversation"),
    str(writes),
)

# 不存在的人格应拒绝
body_bad = {"umos": ["qq:GroupMessage:111"], "persona_id": "不存在的人格"}
glb2["_payload"] = lambda: glb2["_return"](body_bad)
bad = asyncio.run(run_update())
check("不存在的人格被拒绝", bad["status"] == "error", str(bad))

# ---------------------------------------------------------------- 前端接线
print("[frontend]")
api_src = (ROOT / "webui-src/src/api.ts").read_text(encoding="utf-8")
check("apiSessionBindings 已导出", "export const apiSessionBindings" in api_src)
check("apiUpdateSessionBindings 已导出", "export const apiUpdateSessionBindings" in api_src)
view_src = (ROOT / "webui-src/src/views/RolesView.vue").read_text(encoding="utf-8")
check("RolesView 引入 apiSessionBindings", "apiSessionBindings" in view_src)
check("RolesView 有改绑确认弹窗", "批量改绑会话人格" in view_src)
check("改绑按钮按勾选数禁用", ':disabled="!selectedUmos.length"' in view_src)

print("\nRESULT:", "PASS" if not FAILED else f"FAIL {FAILED}")
sys.exit(0 if not FAILED else 1)
