"""@目标解析自检（脚本式，直接 python tests/test_at_target.py）。

v0.16.1 回归：群聊习惯「@机器人 + 指令」唤醒，@机器人自己不能被当成
/好感度 的查询目标；@其它人仍要正确识别（管理员查他人好感度）。
"""

import ast
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILED.append(name)


# 从 main.py 抠出 _at_target 的源码（不 import 整个 astrbot 运行时）
tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
fn = None
for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef) and node.name == "_at_target":
        fn = node
        break
check("main.py 里找到 _at_target", fn is not None)
if fn is None:
    print("\nRESULT: FAIL")
    sys.exit(1)

ns = {"AstrMessageEvent": object}
exec(compile(ast.Module(body=[fn], type_ignores=[]), "main.py", "exec"), ns)
at_target = ns["_at_target"]


class Comp:
    def __init__(self, qq):
        self.qq = qq


def event(self_id, qqs):
    return SimpleNamespace(
        get_self_id=lambda: self_id,
        message_obj=SimpleNamespace(message=[Comp(q) for q in qqs]),
    )


print("[at_target]")
check(
    "@机器人自己 → 返回空（走查自己分支）",
    at_target(event("1845535061", ["1845535061"])) == "",
)
check(
    "@机器人 + @其他人 → 返回其他人",
    at_target(event("1845535061", ["1845535061", "999888"])) == "999888",
)
check(
    "@其他人 → 返回该人",
    at_target(event("1845535061", ["999888"])) == "999888",
)
check(
    "纯文本无 @ → 返回空",
    at_target(event("1845535061", [])) == "",
)
check(
    "@all（qq=all 非数字）→ 返回空",
    at_target(event("1845535061", ["all"])) == "",
)
check(
    "机器人 self_id 为空时 @机器人 → 仍取到该 qq（拿不到自身 id 时的兜底）",
    at_target(event("", ["1845535061"])) == "1845535061",
)

print("\nRESULT:", "PASS" if not FAILED else f"FAIL {FAILED}")
sys.exit(0 if not FAILED else 1)
