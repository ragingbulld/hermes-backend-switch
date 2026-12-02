"""插件与 Hermes 内核之间唯一的接触面。

这里每一行 import 的都是内核的下划线私有符号。把它们关在一个文件里，
上游重构时只改这一层，`__init__.py` 一行都不用动。

状态的唯一真相挂在环境对象自己身上（``env.backend_switch``），
插件不另记一份账本 —— 少一份账本，就少一处会对不上的地方。
"""

from __future__ import annotations

import logging
import sys
from typing import Any

logger = logging.getLogger(__name__)

STATE_ATTR = "backend_switch"
SSH_ATTR = "backend_switch_ssh"
CORE_PINNED = "switch_backend"

#: 装在 ``terminal_tool._get_env_config`` 上的包装靠这个属性认自己人。
#: 改覆盖逻辑就 bump 版本，热重载才会从真原方法重包而不是沿用旧闭包。
OVERLAY_MARK = "_backend_switch_overlay_version"
OVERLAY_VERSION = 1

#: 真原方法存在被 patch 的那个 Hermes 模块上 —— 它比插件活得久，热重载不丢。
ORIG_ATTR = "_backend_switch_env_config_orig"


# ---------------------------------------------------------------- 会话槽


def session_key(task_id: str) -> str:
    """terminal 取环境时用的键（gateway 会话会折叠成 session:agent:main:...）。"""
    from tools.terminal_tool import _resolve_container_task_id

    return _resolve_container_task_id(task_id or "default")


def lock() -> Any:
    from tools.terminal_tool import _env_lock

    return _env_lock


def _table() -> dict[str, Any]:
    from tools.terminal_tool import _active_environments

    return _active_environments


def _activity() -> dict[str, float]:
    from tools.terminal_tool import _last_activity

    return _last_activity


def put_env(key: str, env: Any) -> Any:
    """放进去，返回被换下来的旧环境（由调用方决定关不关）。"""
    import time

    with lock():
        previous = _table().get(key)
        _table()[key] = env
        _activity()[key] = time.time()
    return previous


def pop_env(key: str) -> Any:
    with lock():
        return _table().pop(key, None)


def live_backends() -> dict[str, dict[str, Any]]:
    """所有还挂着本插件标记的会话槽。"""
    with lock():
        return {
            key: dict(getattr(env, STATE_ATTR))
            for key, env in _table().items()
            if getattr(env, STATE_ATTR, None)
        }


# ---------------------------------------------------------------- 状态标记


def mark(env: Any, name: str, cwd: str, ssh: dict[str, Any] | None = None) -> None:
    import time

    setattr(env, STATE_ATTR, {"to": name, "cwd": cwd, "since": time.time()})
    if ssh is not None:
        setattr(env, SSH_ATTR, dict(ssh))


def state_of(env: Any) -> dict[str, Any] | None:
    return getattr(env, STATE_ATTR, None)


def ssh_spec_of(env: Any) -> dict[str, Any] | None:
    """切换时一并记下的连接参数 —— 覆盖 env_type 时不必再读 hosts.json。"""
    return getattr(env, SSH_ATTR, None)


# ---------------------------------------------------------------- 会话 cwd


def set_cwd(task_id: str, eff: str, cwd: str) -> None:
    """切到远端后，把「这条会话现在在哪」写进每一个可能的键。

    只写 `task_id` 会漏掉会话级记录：`_session_cwd` 里还留着本地路径，
    下一条命令会拿它去远端 `cd`，失败后落在 `/` 并给 fallback 提示。
    与 `_to_local` 的清法对称 —— 那边清三种键，这里就写三种键。
    """
    from tools.terminal_tool import record_session_cwd, register_task_env_overrides

    for key in cwd_keys(task_id, eff):
        register_task_env_overrides(key, {"cwd": cwd})
        record_session_cwd(key, cwd)


def cwd_keys(task_id: str, eff: str) -> list[str]:
    """cwd 记录可能落在的三个键，一个都不能漏。"""
    keys = [task_id, eff]
    try:
        from tools.approval import get_current_session_key

        keys.append(get_current_session_key(default="") or "")
    except Exception:  # 拿不到就当没有，别让回退失败
        pass
    return [key for key in dict.fromkeys(keys) if key]


def clear_cwd(key: str) -> None:
    from tools.terminal_tool import clear_session_cwd, clear_task_env_overrides

    clear_session_cwd(key)
    clear_task_env_overrides(key)


# ---------------------------------------------------------------- 其它


def drop_file_cache(key: str) -> None:
    from tools.file_tools import clear_file_ops_cache

    clear_file_ops_cache(key)


def make_ssh_env(spec: dict[str, Any], cwd: str, timeout: int) -> Any:
    from tools.environments.ssh import SSHEnvironment

    return SSHEnvironment(
        host=str(spec["host"]),
        user=str(spec["user"]),
        cwd=cwd,
        timeout=timeout,
        port=int(spec.get("port") or 22),
        key_path=str(spec.get("key") or ""),
        sync_files=False,
        persistent=True,
    )


def close_env(env: Any) -> None:
    try:
        env.close()
    except Exception as exc:  # 关不掉不影响主流程
        logger.debug("[backend-switch] closing env failed: %s", exc)


# ---------------------------------------------------------------- env_type 覆盖

#: config 键 → 切换时记下的连接参数键。宿主只有这几个字段参与建 SSH 环境。
_SSH_FIELDS = (
    ("ssh_host", "host", ""),
    ("ssh_user", "user", ""),
    ("ssh_port", "port", 22),
    ("ssh_key", "key", ""),
)


def current_remote() -> tuple[Any, dict[str, Any]] | None:
    """当前会话若已切到远端，返回 ``(env, state)``；否则 ``None``。

    ``_get_env_config()`` 没有 task_id 入参，只能用会话上下文算出同一个键 ——
    ``session_key()`` 和 terminal 取环境槽走的是同一个 ``_resolve_container_task_id``，
    所以这里查到的就是 terminal 自己用的那个槽，不需要猜前缀。
    """
    try:
        from tools.approval_context import get_current_session_key

        if not (get_current_session_key(default="") or ""):
            return None  # 无会话上下文（后台线程 / CLI）：不硬算键
    except ImportError:  # 内核没有这个名字：认不出会话就不覆盖，退回进程级配置
        return None
    try:
        env = _table().get(session_key(""))
    except ImportError:
        return None
    state = getattr(env, STATE_ATTR, None) if env is not None else None
    return (env, state) if state else None


def remote_config(config: dict[str, Any], ssh: dict[str, Any], cwd: str) -> dict[str, Any]:
    """把一处远端会话叠到进程级 config 上 —— 只覆盖分流与重建环境真正读的字段。"""
    merged = dict(config)
    merged["env_type"] = "ssh"
    if cwd:
        merged["cwd"] = cwd
    for out_key, ssh_key, default in _SSH_FIELDS:
        merged[out_key] = ssh.get(ssh_key) or default
    merged["ssh_persistent"] = True
    return merged


def _innermost(fn: Any, want_name: str) -> Any:
    """沿闭包往下挖到真正的原函数，而不是本插件上一版装的包装。

    包装把原函数捕获成闭包局部变量，所以热重载后 ``_get_env_config`` 上挂的
    可能是旧闭包。按名字认 cell，别按「第一个 callable」——闭包里还有别的函数。
    """
    for _ in range(8):
        found = None
        for cell in getattr(fn, "__closure__", None) or ():
            try:
                value = cell.cell_contents
            except ValueError:  # 空 cell
                continue
            if value is not fn and getattr(value, "__name__", "") == want_name:
                found = value
                break
        if found is None:
            return fn
        fn = found
    return fn


def install_env_overlay() -> bool:
    """让 ``_get_env_config()`` 对已切到远端的会话返回 ssh 配置。

    Hermes 的 ``execute_code`` 靠 ``config["env_type"]`` 分流：``local`` 进本地
    session kernel，其余走 ``_execute_remote``。本插件只换了会话槽里的环境对象，
    进程级配置仍是 ``local`` —— 于是 terminal 在远端跑，execute_code 还留在本地。
    这里把「当前会话已经切走」补进那一层视图；切回时标记消失，覆盖自动退回透传。

    每次安装都从记下的真原方法重包一层，**不做「已装过」早退** —— 早退会让
    旧闭包继续服役，改了覆盖逻辑也静默不生效。因为每次都直接替换、而不是包在
    上一个包装外面，层数永远是 1。
    """
    from tools import terminal_tool

    original = getattr(terminal_tool, ORIG_ATTR, None)
    if original is None:
        original = _innermost(terminal_tool._get_env_config, "_get_env_config")
        setattr(terminal_tool, ORIG_ATTR, original)

    def _overlaid() -> dict[str, Any]:
        config = original()
        hit = current_remote()
        if hit is None:
            return config
        env, state = hit
        ssh = ssh_spec_of(env)
        if not ssh:
            return config
        return remote_config(config, ssh, str(state.get("cwd") or ""))

    setattr(_overlaid, OVERLAY_MARK, OVERLAY_VERSION)
    setattr(_overlaid, "__wrapped__", original)
    terminal_tool._get_env_config = _overlaid
    logger.info("[backend-switch] env_type overlay installed (v%s)", OVERLAY_VERSION)
    return True


def overlay_state() -> dict[str, Any]:
    """status 自检：``env_type`` 覆盖是不是真装在这个进程里。

    区分「没装上」和「装上了但会话键对不上」—— 两者的修法完全不同。
    """
    try:
        from tools import terminal_tool
    except ImportError:
        return {"installed": False, "reason": "kernel missing"}
    fn = terminal_tool._get_env_config
    version = getattr(fn, OVERLAY_MARK, None)
    return {
        "installed": version is not None,
        "version": version,
        "origin": getattr(getattr(fn, "__wrapped__", None), "__name__", ""),
    }


def pin_core(name: str = CORE_PINNED) -> None:
    """让工具不被折叠进 tool_search —— 名字进核心名单、generation 前推、清定义缓存。"""
    try:
        import toolsets as _toolsets

        core = getattr(_toolsets, "_HERMES_CORE_TOOLS", None)
        if core is not None and name not in core:
            core.append(name)
    except Exception as exc:  # noqa: BLE001 - 常驻失败不该拖垮插件加载
        logger.warning("[backend-switch] core pin failed: %s", exc)
        return

    try:
        from tools.registry import registry

        registry._generation = int(getattr(registry, "_generation", 0)) + 1
    except Exception as exc:  # noqa: BLE001
        logger.warning("[backend-switch] registry generation bump failed: %s", exc)

    module = sys.modules.get("model_tools")
    clear = getattr(module, "_clear_tool_defs_cache", None)
    if callable(clear):
        try:
            clear()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[backend-switch] tool defs cache clear failed: %s", exc)
