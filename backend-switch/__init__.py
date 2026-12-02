"""Session-scoped execution backend switch.

把**当前会话**的 terminal / 文件 / 代码执行工具换到另一台机器上跑；
新会话没有这条记录，按 config.yaml 的 terminal.backend 走（默认 local）。

机制只有两条，因为 Hermes 本来就把执行环境按会话缓存：

* 切换 —— 往会话的环境槽放一个连好线的 SSHEnvironment，并把会话 cwd 指到远端；
* 切回 —— 把槽弹掉、清掉 cwd 与文件缓存，下一次调用自然回落 local。

内核私有符号全部关在 ``bridge`` 里；状态的唯一真相挂在环境对象自己身上。
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping

from . import bridge

logger = logging.getLogger(__name__)

PLUGIN_DIR = Path(__file__).parent
CONFIG_PATH = PLUGIN_DIR / "hosts.json"
AUDIT_PATH = Path.home() / ".hermes" / "logs" / "backend_switch.jsonl"

LOCAL = "local"
PROBE_TIMEOUT = 10
SSH_CONNECT_TIMEOUT = 8
ENV_TIMEOUT = 60

_SCHEMA = {
    "name": "switch_backend",
    "description": (
        "把当前会话的执行后端整台切走：terminal、read_file/write_file/patch/search_files、"
        "execute_code 换到目标机器上跑，cwd 一起过去；只影响当前会话，新会话仍是 local。"
        "web_search、browser、知识库、记忆、定时任务不跟着换，仍在原处。"
        "不知道有哪些机器、或现在在哪台，用 to='status' 看（机器可在 hosts.json 写 note 作备注）。"
        "目标机器缺 python3 或 rg 时，execute_code / search_files 在那边不可用，"
        "切换返回的 degraded 会列出来。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "to": {
                "type": "string",
                "description": "local = 切回本机；status = 只看状态与可用机器；其余 = status 列出的机器名。",
            },
        },
        "required": ["to"],
    },
}


# ---------------------------------------------------------------- 配置与探针


def _load_hosts() -> dict[str, dict[str, Any]]:
    """读 hosts 白名单。读不到就是空的 —— 不接受任何未配置的机器。"""
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("[backend-switch] cannot read %s: %s", CONFIG_PATH, exc)
        return {}
    hosts = raw.get("hosts") if isinstance(raw, dict) else None
    if not isinstance(hosts, dict):
        return {}
    return {str(name): spec for name, spec in hosts.items() if isinstance(spec, dict)}


def _ssh_prefix(spec: dict[str, Any]) -> list[str]:
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT}"]
    if spec.get("key"):
        cmd += ["-i", str(spec["key"]), "-o", "IdentitiesOnly=yes"]
    if spec.get("port"):
        cmd += ["-p", str(spec["port"])]
    cmd.append(f"{spec['user']}@{spec['host']}")
    return cmd


def _probe(spec: dict[str, Any]) -> dict[str, Any]:
    """连上去看一眼：通不通、什么系统、python3 / rg 在不在。"""
    script = (
        "echo OK; "
        "uname -o 2>/dev/null || echo unknown; "
        "command -v python3 >/dev/null 2>&1 && echo PY3=1 || echo PY3=0; "
        "command -v rg >/dev/null 2>&1 && echo RG=1 || echo RG=0"
    )
    try:
        done = subprocess.run(
            [*_ssh_prefix(spec), script],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"reachable": False, "error": f"{type(exc).__name__}: {exc}"}

    lines = [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]
    if done.returncode != 0 or not lines or lines[0] != "OK":
        detail = (done.stderr or done.stdout or "").strip()[:300]
        return {"reachable": False, "error": detail or f"ssh exit {done.returncode}"}

    return {
        "reachable": True,
        "platform": lines[1] if len(lines) > 1 else "unknown",
        "python3": "PY3=1" in lines,
        "ripgrep": "RG=1" in lines,
    }


def _audit(entry: dict[str, Any]) -> None:
    try:
        AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("[backend-switch] audit write failed: %s", exc)


# ---------------------------------------------------------------- 动作


SECTION_ID = "backend-switch.hosts"


def _hosts_section(_session: Mapping[str, Any]) -> str:
    """把 hosts.json 现成渲染成一小段：有哪些机器、备注、默认 cwd。

    会话开始时求值一次，core 逐字冻结进 prompt —— 改 hosts.json 不用重载插件，
    下一个新会话自然带上新机器。没有机器时返回空串，core 会整段跳过。
    """
    hosts = _load_hosts()
    if not hosts:
        return ""
    lines = ["## 可切换后端", "`switch_backend` 除 local 外可整台切到："]
    for name, spec in sorted(hosts.items()):
        label = str(spec.get("note") or "").strip()
        target = f"{spec.get('user')}@{spec.get('host')}"
        cwd = spec.get("remote_cwd")
        head = f"- {name}" + (f"（{label}）" if label else "")
        lines.append(f"{head}：{target}" + (f"，cwd `{cwd}`" if cwd else ""))
    return "\n".join(lines)


def _host_brief(spec: dict[str, Any]) -> dict[str, Any]:
    """status 里一台机器的样子：target 够认路，note 有才给 —— 可选字段不该占位成 null。"""
    brief: dict[str, Any] = {
        "target": f"{spec.get('user')}@{spec.get('host')}",
        "cwd": spec.get("remote_cwd"),
    }
    note = str(spec.get("note") or "").strip()
    if note:
        brief["note"] = note
    return brief


def _status_payload() -> dict[str, Any]:
    live = bridge.live_backends()
    hosts = _load_hosts()
    return {
        "ok": True,
        "backend": live or LOCAL,
        "hosts": {name: _host_brief(spec) for name, spec in hosts.items()},
        "scope": "当前会话；新会话默认 local",
        # 自检：env_type 覆盖是否装在本进程 —— 没装说明插件改了但宿主还没重载。
        "overlay": bridge.overlay_state(),
    }


def _to_local(task_id: str, eff: str) -> dict[str, Any]:
    env = bridge.pop_env(eff)
    bridge.drop_file_cache(eff)
    for key in bridge.cwd_keys(task_id, eff):
        bridge.clear_cwd(key)

    previous = (bridge.state_of(env) or {}).get("to", LOCAL) if env is not None else LOCAL
    if env is not None:
        bridge.close_env(env)

    _audit({"ts": time.time(), "session": eff, "from": previous, "to": LOCAL, "ok": True})
    return {"ok": True, "backend": LOCAL, "previous": previous, "session": eff}


def _to_remote(task_id: str, eff: str, name: str, spec: dict[str, Any]) -> dict[str, Any]:
    remote_cwd = str(spec.get("remote_cwd") or "~")
    caps = _probe(spec)
    if not caps.get("reachable"):
        _audit({"ts": time.time(), "session": eff, "from": LOCAL, "to": name,
                "ok": False, "error": caps.get("error")})
        return {"ok": False, "backend": LOCAL, "error": f"{name} 连不上：{caps.get('error')}"}

    env = bridge.make_ssh_env(spec, remote_cwd, ENV_TIMEOUT)
    previous = bridge.put_env(eff, env)
    bridge.mark(env, name, remote_cwd, spec)
    bridge.set_cwd(task_id, eff, remote_cwd)
    bridge.drop_file_cache(eff)
    if previous is not None and previous is not env:
        bridge.close_env(previous)

    _audit({"ts": time.time(), "session": eff, "from": LOCAL, "to": name,
            "ok": True, "cwd": remote_cwd, "capabilities": caps})

    missing = [tool for tool, flag in (("execute_code", "python3"), ("search_files", "ripgrep"))
               if not caps.get(flag)]
    return {
        "ok": True,
        "backend": name,
        "target": f"{spec.get('user')}@{spec.get('host')}",
        "cwd": remote_cwd,
        "platform": caps.get("platform"),
        "session": eff,
        "degraded": missing,
        "note": "只影响当前会话；切回用 to='local'" + (
            f"；远端没有 {' / '.join(missing)}，对应工具在这儿不可用" if missing else ""),
    }


def _switch(args: dict[str, Any], task_id: str | None = None) -> dict[str, Any]:
    target = str((args or {}).get("to") or "").strip()
    if not target or target == "status":
        return _status_payload()

    task_id = task_id or "default"
    eff = bridge.session_key(task_id)

    if target == LOCAL:
        return _to_local(task_id, eff)

    hosts = _load_hosts()
    spec = hosts.get(target)
    if spec is None:
        choices = ", ".join(hosts) or "(hosts.json 为空)"
        return {"ok": False, "error": f"未知机器 {target!r}；可选：local、status、{choices}"}
    if not spec.get("host") or not spec.get("user"):
        return {"ok": False, "error": f"{target} 的配置缺 host 或 user"}

    return _to_remote(task_id, eff, target, spec)


def _handler(args: dict[str, Any], task_id: str | None = None, **_: Any) -> str:
    try:
        return json.dumps(_switch(args, task_id), ensure_ascii=False)
    except Exception as exc:  # 工具层永远给结构化的失败，不抛栈
        logger.exception("[backend-switch] switch failed")
        return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)


def register(ctx: Any) -> None:
    ctx.register_tool(
        name=bridge.CORE_PINNED,
        toolset="terminal",
        schema=_SCHEMA,
        handler=_handler,
        check_fn=lambda: True,
        emoji="🖥️",          # 工具行图标；中文名见 tool-labels/labels.json
    )
    # 机器清单冻进新会话 prompt：模型不调 status 也知道能切哪台、那台是干嘛的。
    try:
        ctx.register_system_prompt_section(SECTION_ID, _hosts_section, position="after_memory")
    except Exception as exc:      # 已注册（热重载）/ 宿主不收：都不该拖垮工具注册
        logger.warning("[backend-switch] prompt section skipped: %s", exc)
    # 让 env_type 跟着会话走：否则 execute_code 只认进程级配置，切了也还在本地跑。
    bridge.install_env_overlay()
    bridge.pin_core()
    logger.info("[backend-switch] registered %s", bridge.CORE_PINNED)
