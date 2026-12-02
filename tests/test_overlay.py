"""bridge.install_env_overlay 的行为单测：不碰真内核，全用替身。"""
import importlib
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

BASE_CONFIG = {
    "env_type": "local",
    "cwd": "/root",
    "ssh_host": "",
    "ssh_user": "",
    "ssh_port": 22,
    "ssh_key": "",
    "ssh_persistent": True,
    "lifetime_seconds": 3600,
}
REMOTE_SSH = {"host": "192.0.2.10", "user": "devuser", "port": 22, "key": ""}


def build_fakes():
    session_key = {"value": "session:A"}
    table = {}
    state = {"original": lambda: dict(BASE_CONFIG)}

    terminal_tool = types.ModuleType("tools.terminal_tool")
    terminal_tool._get_env_config = state["original"]
    terminal_tool._active_environments = table
    terminal_tool._resolve_container_task_id = lambda task_id: session_key["value"]
    terminal_tool._env_lock = __import__("threading").Lock()
    terminal_tool._last_activity = {}
    terminal_tool.register_task_env_overrides = lambda *a, **k: None

    approval_context = types.ModuleType("tools.approval_context")
    approval_context.get_current_session_key = lambda default="": session_key["value"]

    tools_pkg = types.ModuleType("tools")
    tools_pkg.terminal_tool = terminal_tool
    tools_pkg.approval_context = approval_context

    sys.modules["tools"] = tools_pkg
    sys.modules["tools.terminal_tool"] = terminal_tool
    sys.modules["tools.approval_context"] = approval_context
    return session_key, table, terminal_tool, state


def attach(table, key, cwd, ssh):
    env = types.SimpleNamespace(backend_switch={"to": "pc241", "cwd": cwd, "since": 0})
    env.backend_switch_ssh = dict(ssh)
    table[key] = env
    return env


def depth(fn):
    """数包装层数：沿 __wrapped__ 一直往下走。"""
    n = 0
    while getattr(fn, "__wrapped__", None) is not None:
        fn = fn.__wrapped__
        n += 1
    return n


def main():
    session_key, table, terminal_tool, state = build_fakes()

    sys.path.insert(0, str(REPO_ROOT))
    bridge = importlib.import_module("backend-switch.bridge")

    assert bridge.install_env_overlay() is True
    wrapped = terminal_tool._get_env_config
    assert depth(wrapped) == 1, f"装一次应只有一层，实际 {depth(wrapped)}"

    # 1) 未切换：原样透传
    assert wrapped()["env_type"] == "local"
    print("1 未切换 -> local  OK")

    # 2) 别的会话切走，不许串味
    attach(table, "session:OTHER", "/srv/app", REMOTE_SSH)
    assert wrapped()["env_type"] == "local", "别的会话切走不该影响当前会话"
    print("2 会话不匹配 -> local  OK")

    # 3) 当前会话切走：覆盖成 ssh，连接参数齐，其余字段原样
    attach(table, "session:A", "/srv/app", REMOTE_SSH)
    cfg = wrapped()
    assert cfg["env_type"] == "ssh", cfg
    assert cfg["ssh_host"] == "192.0.2.10"
    assert cfg["ssh_user"] == "devuser"
    assert cfg["ssh_port"] == 22
    assert cfg["cwd"] == "/srv/app"
    assert cfg["lifetime_seconds"] == 3600, "非覆盖字段必须原样保留"
    print("3 当前会话切走 -> ssh + 参数齐  OK")

    # 4) 切回：标记消失即透传
    table.pop("session:A")
    assert wrapped()["env_type"] == "local", "切回后必须立刻退回 local"
    print("4 切回 -> local  OK")

    # 5) 重复安装：幂等（行为不变），但不许早退 —— 每次换成新闭包
    before = terminal_tool._get_env_config
    for _ in range(2):
        assert bridge.install_env_overlay() is True
    after = terminal_tool._get_env_config
    assert after is not before, "重复安装必须换上新闭包，不能沿用旧的"
    assert depth(after) == 1, f"连装三次后层数应仍为 1，实际 {depth(after)}"
    assert after.__wrapped__ is state["original"], "真原方法必须被保住"
    print("5 连装三次 -> 换成新闭包、仍一层、原方法未动  OK")

    # 6) 再装一次后逻辑照常（幂等的判据是行为，不是身份）
    attach(table, "session:A", "/srv/app", REMOTE_SSH)
    assert after()["env_type"] == "ssh", "重装后覆盖逻辑仍要生效"
    table.pop("session:A")
    assert after()["env_type"] == "local", "重装后切回仍要透传"
    print("6 重装后行为不变  OK")

    # 7) 老内核缺符号：认不出会话就透传，不能炸
    def _boom(default=""):
        raise ImportError("no such symbol")

    sys.modules["tools.approval_context"].get_current_session_key = _boom
    assert after()["env_type"] == "local", "认不出会话应退让而不是抛错"
    print("7 内核缺符号 -> 透传不崩  OK")

    print("\nALL PASS")


if __name__ == "__main__":
    main()
