"""按调用指定后端：`host` 参数把执行类工具路由到目标机器。

只做两件事，全部在插件层，不碰内核源码：

1. **入口** —— schema 注入 `host`（必填）、`pre_tool_call` 门禁校验，通过后把
   `<会话>#<机器名>` 编进 `task_id`。这是落点的唯一权威，每次调用各带各的。
2. **执行侧** —— 认这个后缀，把 env / cwd / 文件后端 / kernel 都指到目标机器。

`execute_code` 也走这条路：内核按进程级 `TERMINAL_ENV` 决定本地 kernel 还是
远程 RPC，`_install_code_route` 用 contextvar 只在本次调用内把它掰成 `ssh`，
`_install_env_config_route` 让 `_get_env_config()` 认这个覆盖 —— 并发会话
读到的仍是全局值。

**为什么改 `_active_environments` 而不是逐处打补丁**：内核的 `_get_file_ops`、
`_resolve_path_for_task`、`_terminal_env_type_for_task`、`_get_or_create_env`
全都读它。只换这一处，整条链路天然一致；逐个 patch 等于跟内核的内部分支赛跑。

九个安装步骤见 `install()`：`legacy` / `env` / `cwd` / `env_config` / `scope` /
`code` / `task_id` / `parallel` / `schema`。前五个是「换机器要跟着换的东西」，
后四个是「让并发也看得见 host」。
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import socket
import time
from pathlib import Path
from typing import Any

from .hosts import ENV_TIMEOUT, close_env, host_tags, load_hosts, make_ssh_env

logger = logging.getLogger(__name__)

HOST_FIELD = "host"
LOCAL = "local"

#: 需要把 host 编进并行判断的工具。内核按工具名（`_PARALLEL_SAFE_TOOLS`）和文件
#: 路径判并行，两处都看不见 host 这一维：`execute_code` 被整类排除，文件工具则是
#: 同一路径跨两台机器被判成冲突。这一个集合同时喂给两处修复 ——
#: `_install_task_id_route` 把落点编进 `task_id`（正确性），
#: `_install_parallel_by_host` 把 host 铸进作用域（并行度）。
#: `terminal` 不在其中：它的策略检查写在 `terminal_approval_batch._TerminalSlot.prepare()`
#: 里，并行路径不经过那次 prepare，漏掉审批比多等一次严重得多。它仍然编 `task_id`
#: （见 `_install_task_id_route`），只是不放行并行 —— 落点要准，审批也不许漏。
HOST_SCOPED_TOOLS: frozenset[str] = frozenset({
    "read_file", "write_file", "search_files", "patch", "execute_code",
})

#: 只有真正碰执行环境的工具才要 host。web_search / browser / 知识库 / 记忆
#: 都在服务器上跑，给它们加这个参数只会制造「以为切了其实没切」的错觉。
#:
#: 展示用有序元组（terminal 最常用放第一），判断用 frozenset。
ROUTED_ORDER: tuple[str, ...] = (
    "terminal",
    "read_file",
    "write_file",
    "search_files",
    "patch",
    "execute_code",
)
ROUTED = frozenset(ROUTED_ORDER)

HOST_DESCRIPTION = (
    "在哪台机器上执行：`local` 是服务器本机，其余是配置里的机器名，"
    "清单见 system prompt 的「执行后端」段。"
)

#: `host` 在 schema 里的字段形态，注入时统一用它。
HOST_SCHEMA = {"type": "string", "description": HOST_DESCRIPTION}

#: 2026-12-02 的旧版本会在工具描述最前面钉一句「必填」。现在必填由 `required`
#: 在协议层保证，描述不再重复喊 —— 这个常量只剩一个用途：把旧版本写进注册表
#: 的那句清掉，让源头的状态与加载历史无关。
_LEGACY_HINT_PREFIX = (
    f"`{HOST_FIELD}` 必填：`local` = 服务器本机，其余见 system prompt 的「执行后端」段。\n\n"
)


def _strip_legacy_hint(text: str) -> str:
    """去掉旧版本钉的前缀，其余一个字不动。"""
    return (
        text[len(_LEGACY_HINT_PREFIX) :]
        if text.startswith(_LEGACY_HINT_PREFIX)
        else text
    )


def _ensure_required(params: dict, field: str) -> None:
    """把 `field` 追加进 `required`：去重、保序、原地改。"""
    params["required"] = [
        *[r for r in (params.get("required") or ()) if r != field], field
    ]


def _host_menu(exclude: str = "") -> str:
    """拦截时给模型看的可选值清单：一行一台、带备注与系统，直接能抄。

    ``exclude`` 用于「这台连不上」的场景 —— 把出问题的那台摘掉，剩下的才是
    真能选的。缺参数时不传，列全表。
    """
    lines = [] if exclude == LOCAL else [f'  host="{LOCAL}"    服务器本机']
    for name, spec in sorted(_specs().items()):
        if name == exclude:
            continue
        tags = host_tags(spec, " · ")
        lines.append(f'  host="{name}"    {tags}' if tags else f'  host="{name}"')
    return "\n".join(lines) or "  （没有其他可用机器）"

#: 会话槽：`_active_environments` 的 key → (机器名, 配置指纹)。
#:
#: **落点的权威是 `task_id` 后缀**（`<会话>#<机器名>`：入口编、执行侧认，每次调用
#: 各带各的，并发不互相覆盖）。槽只是兜底 —— 不经入口 handler 的内部路径
#: （background / cron 之类）没有后缀，才回到这里查「这个会话最后一次要去哪台」。
#:
#: 内核把执行环境按 task_id 存在 `_active_environments` 里，`terminal`、文件工具、
#: 路径解析**全都从那儿取** —— 只换 key 一处，整条链路天然一致；
#: 早先给文件工具 patch `_get_file_ops`、再补 `_terminal_env_type_for_task`，
#: 是一层层打补丁，key 一换全都不需要。
#:
#: 存指纹是为了认配置变更：`hosts.json` 里换了 IP/端口/用户，光看机器名会以为
#: 「还是这台，直接复用」，于是继续连着旧地址。
#:
#: 别再额外记一张按 task_id 的映射表：hook 拿原始 task_id、`_acquire_env` 拿
#: effective_task_id，两份口径一对不上就互相看不见（实测踩过）。
_SLOT: dict[str, tuple[str, str]] = {}


# ---------------------------------------------------------------- 机器清单


def _specs() -> dict[str, dict[str, Any]]:
    """hosts 白名单 —— 读不到就是空的，不接受任何未配置的机器。"""
    return load_hosts()


def _spec(host: str) -> dict[str, Any] | None:
    return _specs().get(host)


def _remote_cwd(host: str) -> str:
    """这台机器的默认工作目录；配置里没写就落到远端家目录。"""
    return str((_spec(host) or {}).get("remote_cwd") or "~")


def _spec_fingerprint(host: str) -> str:
    """连这台机器用到的全部参数。变了就得重建连接，不能只比机器名。"""
    spec = _spec(host) or {}
    return "|".join(
        str(spec.get(field) or default)
        for field, default in (
            ("host", ""), ("port", 22), ("user", ""), ("key", ""), ("remote_cwd", "~"),
        )
    )


def allowed_names() -> list[str]:
    return [LOCAL, *_specs().keys()]


# ---------------------------------------------------------------- 槽路由


def _slot_key(task_id: Any) -> str:
    """槽的 key：会话标识，**不带机器名**。

    槽要能被「还没决定去哪台」的调用查到，所以不能把机器名编进去；落点 key
    另算（`<base>#<机器名>`，见 `_split_routed_key`）。取内核的原始规则（patch
    前的那个），否则热加载后会读到本插件自己包装过的版本，多拼一段后缀。
    """
    from tools import terminal_tool as tt

    raw = str(task_id or "default")
    resolve = getattr(tt, "_host_route_orig_resolve_task_id", None) or tt._resolve_container_task_id
    try:
        return resolve(raw)
    except Exception:      # 内核私有函数改名/换签名时退化成原值
        return raw


def _split_routed_key(task_id: Any) -> tuple[str, str] | None:
    """`<会话>#<机器名>` → `(会话, 机器名)`；不是这个形态就 `None`。

    落点 key 由插件自己拼、自己消费，机器名只认 `hosts.json` 里配置过的
    以及 `local` —— 别的 `#` 交给内核按原规则处理。

    这个后缀同时是**并发隔离的载体**：会话槽 `_SLOT` 每会话一格，两个 host 并发
    调用会互相覆盖（实测：A 段读到 B 段的机器名，于是去连了别人的机器）；
    编进 `task_id` 之后每次调用各带各的，谁也不碰谁。

    `local` 也算一种机器名：不带后缀就退回「会话默认环境」，而那个 key 的
    plan 可能已被同批的远端调用 `_retarget_plan` 改成 ssh —— 本地读会真的
    去连远端机器（实测：同批 `7840h` + `local` 读 `/etc/machine-id`，
    `local` 拿到了 7840h 的值）。
    """
    raw = str(task_id or "")
    head, sep, tail = raw.rpartition("#")
    if sep and head and (tail in _specs() or tail == LOCAL):
        return head, tail
    return None


def _ensure_env(host: str) -> Any:
    """建一条到目标机器的环境。切走时关掉，不做长期池 —— 同槽连续调用本就复用。"""
    spec = _spec(host)
    if spec is None or not spec.get("host") or not spec.get("user"):
        raise LookupError(f"未知或配置不全的机器 {host!r}")
    return make_ssh_env(spec, _remote_cwd(host), ENV_TIMEOUT)


def _forget_file_ops(key: str) -> None:
    """丢掉该会话缓存的文件操作对象，逼内核按新槽重建。"""
    from tools import file_tools

    cache = getattr(file_tools, "_file_ops_cache", None)
    lock = getattr(file_tools, "_file_ops_lock", None)
    if cache is None or lock is None:
        return
    with lock:
        cache.pop(key, None)


def _align_cwd(env: Any, host: str) -> str:
    """把 env 的 cwd 对齐到远端目录，并打上来源标记，返回该目录。

    env 自己的 cwd 是 `cd` 的落点；`_host_route_host` 让
    `_resolve_command_cwd` 认出这是本插件摆进槽的环境（它的优先级里
    「会话 cwd 记录」排在 `plan.cwd` 前面，能用别的 key 盖住正确答案）。
    """
    cwd = _remote_cwd(host)
    for attr, value in (
        ("cwd", cwd),
        ("_host_route_host", host),
        ("_host_route_fingerprint", _spec_fingerprint(host)),
    ):
        if getattr(env, attr, None) != value:
            try:
                setattr(env, attr, value)
            except AttributeError:
                pass
    return cwd


def _connection_failure_types() -> tuple[type, ...]:
    """「连不上」这一类异常：配置不全、网络不可达、SSH 握手超时。

    内核的 `EnvironmentConnectionError` 继承 ``RuntimeError`` 而**不是** ``OSError``，
    只 catch OSError 会漏掉它，落进兜底分支后一旦放行，命令就会静默跑在本地。
    """
    types: list[type] = [LookupError, OSError, TimeoutError]
    try:
        from tools.environments.base import EnvironmentConnectionError

        types.append(EnvironmentConnectionError)
    except ImportError:
        logger.warning(
            "[host-route] EnvironmentConnectionError 缺失，连不上会归到「路由失败」"
        )
    return tuple(types)


_CONNECTION_FAILURES = _connection_failure_types()

#: SSH 原始 stderr 里认得出的几类，翻成人话。认不出来的原样给（截断）。
_CONNECT_REASONS: tuple[tuple[str, str], ...] = (
    ("timed out", "连接超时"),
    ("connection refused", "端口拒绝连接"),
    ("permission denied", "认证失败"),
    ("no route to host", "网络不可达"),
    ("network is unreachable", "网络不可达"),
    ("could not resolve hostname", "域名解析失败"),
    ("connection reset", "连接被重置"),
    ("host key verification failed", "主机密钥校验失败"),
)


def _connect_reason(exc: BaseException) -> str:
    """把连不上的原始 stderr 翻成一句话。

    直接回 `EnvironmentConnectionError: SSH connection failed: ssh: connect to host
    192.0.2.1 port 22: Connection timed out` 是给开发者看的，模型和用户要的只有
    「为什么」和「换什么」。
    """
    text = str(getattr(exc, "reason", "") or exc)
    lowered = text.lower()
    for needle, label in _CONNECT_REASONS:
        if needle in lowered:
            return label
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    return first_line[:100] or type(exc).__name__


def _host_endpoint(host: str) -> str:
    """`user@addr:port`，配置拿不全就退化成机器名。"""
    spec = _spec(host) or {}
    addr = str(spec.get("host") or "")
    if not addr:
        return host
    user = str(spec.get("user") or "")
    port = int(spec.get("port") or 22)
    who = f"{user}@{addr}" if user else addr
    return who if port == 22 else f"{who}:{port}"


def _route_slot(task_id: Any, host: str) -> None:
    """预热目标机器的环境，并把会话槽指向它。

    两个 key，各管一件事：`base` 是会话标识，`_SLOT` 用它记「这次去哪台」；
    `key = base#机器名` 是落点标识，环境、cwd、文件缓存都用它 —— 与入口编进
    `task_id` 的后缀同口径，预热出来的 env 就是执行时查到的那个。

    换机器**不关**旧连接：它在另一个 key 下，下次切回来直接复用（idle reaper 收尾）。
    只有「同一台机器改了地址」才重建 —— 那时 key 相同、配置指纹不同。

    `_SLOT` 只是兜底：所有入口调用现在都带后缀，执行侧直接从 `task_id` 认落点；
    槽留给不经入口 handler 的内部路径（background / cron 之类）。
    """
    from tools import terminal_tool as tt

    base = _slot_key(task_id)
    wanted = (host, _spec_fingerprint(host)) if host != LOCAL else (LOCAL, "")
    _SLOT[base] = wanted
    # 落点 key 用本次的 `base` + `host` 直接拼，不从 `_SLOT` 反查：槽每会话一格，
    # 并发调用（同一会话两个 host）时读到的是别人刚写的机器名，两条连接会挤到
    # 同一个 key 上互相覆盖（实测：A 段 `slot=pc241` 却算出 `#7840h` 的 key）。
    # `local` 也带后缀：入口编的 task_id 就是 `<base>#<host>`，这里口径不同的话，
    # 预热出来的 env 和执行时查的不是同一个 —— 本地调用会退回会话默认环境，
    # 而那个 key 的 plan 已被同批远端调用 `_retarget_plan` 改成 ssh
    # （实测：`local` 读回了 7840h 的 machine-id）。
    key = f"{base}#{host}"
    fingerprint = wanted[1]

    with tt._env_lock:
        live = tt._active_environments.get(key)
        # 复用条件读 env 自己记的指纹，而不是槽里的「上一个」：换过机器之后，
        # 槽里存的是别人，比不出「这台机器的配置动没动」（实测踩过）。
        if (
            host != LOCAL
            and live is not None
            and getattr(live, "_host_route_fingerprint", None) == fingerprint
        ):
            tt._last_activity[key] = time.time()
            keep = live
            stale = None
        else:
            keep = None
            stale = tt._active_environments.pop(key, None) if live is not None else None

    if keep is not None:
        _evict_orphan_kernels()
        tt.register_task_env_overrides(key, {"cwd": _align_cwd(keep, host)})
        return

    # 建连接在锁外：SSH 握手几百毫秒，不该占着全局 env 锁。
    if host == LOCAL:
        fresh = None
    else:
        try:
            fresh = _ensure_env(host)
        except BaseException:
            # 旧 env 上面已经从槽里摘下来了（否则会和新建的抢同一个 key），这里必须
            # 收尾：关掉旧连接，并把 _SLOT 一起清掉 —— 只清一半会让「槽空但记号还在」，
            # 下次同 host 调用靠 `live is None` 才碰巧自愈。失败就把状态归零。
            with tt._env_lock:
                _SLOT.pop(base, None)
            if stale is not None:
                close_env(stale)
            raise

    with tt._env_lock:
        if fresh is None:
            _SLOT.pop(base, None)
        else:
            tt._active_environments[key] = fresh
            tt._last_activity[key] = time.time()

    # 文件操作对象按 task 缓存，槽换了它不失效 —— 留着旧的就会继续读写本地。
    _forget_file_ops(key)

    if fresh is None:
        # 回本地：清掉远端 cwd 记录，让内核按默认根目录来。
        tt.clear_task_env_overrides(key)
        tt.clear_session_cwd(key)
    else:
        tt.register_task_env_overrides(key, {"cwd": _align_cwd(fresh, host)})

    # kernel 必须跟着槽里的 env：内核的 kernel key 只有 `env_type`、不含 host，
    # 换机器后同一个 key 会命中上一台的 kernel，代码实际跑在旧机器上
    # （实测：`execute_code(host=7840h)` 返回了 pc241 的主机名）。
    # 先摘 kernel 再关旧 env —— kill 还得用那条连接。
    _evict_orphan_kernels()
    if stale is not None:
        close_env(stale)


# ---------------------------------------------------------------- 环境路由


def _retarget_plan(plan: Any, host: str) -> None:
    """把 plan 的 cwd 和 env_type 指向远端目录。

    `_ExecPlan` 是普通 dataclass，字段可写。真正的 cwd 兜底在
    `_install_cwd_route`（会话记录会抢答）；这里只是让 plan 自身不自相矛盾。

    `env_type` 必须一起改：`_spawn` 只按 `env_type == "local"` 决定走
    `spawn_local` 还是 `spawn_via_env`，不改的话 background 进程会在本地起
    —— 命令进了本机的 shell，`host` 看着生效其实没生效。

    上游若把 plan 改成 frozen，退化成不重定向而不是让整次调用失败。
    """
    try:
        plan.cwd = _remote_cwd(host)
        plan.env_type = "ssh"
    except AttributeError as exc:
        logger.debug("[host-route] plan not rewritable: %s", exc)


def _install_env_route() -> None:
    from tools import terminal_tool

    original = getattr(terminal_tool, "_host_route_orig_acquire", None)
    if original is None:
        original = terminal_tool._acquire_env
        terminal_tool._host_route_orig_acquire = original

    def routed_acquire(plan: Any, task_id: Any) -> Any:
        # 带后缀的调用各带各的落点，不看会话槽 —— 槽每会话一格，同批两个调用
        # 会互相覆盖（实测：`local` 读到远端刚写的槽，`_retarget_plan` 把它
        # 送去连了那台机器，读回的是别人的 machine-id）。无后缀的调用
        # （内核自己发起的、不经入口 handler 的路径）才退回读槽。
        effective = getattr(plan, "effective_task_id", None) or task_id
        routed = _split_routed_key(effective)
        if routed is not None:
            if routed[1] != LOCAL:
                _retarget_plan(plan, routed[1])
            return original(plan, task_id)

        slot = _SLOT.get(_slot_key(effective))
        if not slot or slot[0] == LOCAL:
            return original(plan, task_id)
        _retarget_plan(plan, slot[0])
        return original(plan, task_id)

    terminal_tool._acquire_env = routed_acquire
    logger.info("[host-route] env route installed")


def _install_cwd_route() -> None:
    """远端命令的 cwd 以配置为准，不让会话 cwd 记录抢答。

    `_resolve_command_cwd` 的顺序是 `workdir > 会话 cwd 记录 > plan.cwd`；
    会话记录那条用的是另一个 key（`get_current_session_key()`），我们写的
    记录盖不住它 —— 于是远端 `cd /usr/local/lib/hermes-agent` 失败、退到 `/`。
    这里按 env 上的标记认领，只影响本插件摆进槽的环境。
    """
    from tools import terminal_tool

    original = getattr(terminal_tool, "_host_route_orig_command_cwd", None)
    if original is None:
        original = terminal_tool._resolve_command_cwd
        terminal_tool._host_route_orig_command_cwd = original

    def routed_command_cwd(**kwargs: Any) -> str:
        host = getattr(kwargs.get("env"), "_host_route_host", None)
        if host and not kwargs.get("workdir"):
            return _remote_cwd(host)
        return original(**kwargs)

    terminal_tool._resolve_command_cwd = routed_command_cwd
    logger.info("[host-route] cwd route installed")


#: `execute_code` 的远程判定读进程级 `TERMINAL_ENV`，不认会话槽。用 contextvar 只在本次调用内
#: 掰成 `ssh`，不写全局配置 —— 并发会话里别的请求照样读到 `local`。
_ENV_OVERRIDE: contextvars.ContextVar = contextvars.ContextVar("host_route_env_type", default=None)


def _install_env_config_route() -> None:
    """让 `_get_env_config()` 认本次调用的覆盖值。

    `execute_code` 按 `env_type != "local"` 决定走远程 RPC 还是本地 kernel，而 `env_type`
    来自 `_get_env_config()`。槽指向远程时这里把它掰成 `ssh`，其余键原样 —— 只影响读配置
    的那一瞬，进程级配置不动。
    """
    from tools import terminal_tool as tt

    original = getattr(tt, "_host_route_orig_env_config", None)
    if original is None:
        original = tt._get_env_config
        tt._host_route_orig_env_config = original

    def routed_env_config():
        cfg = original()
        override = _ENV_OVERRIDE.get()
        if override and cfg.get("env_type") != override:
            cfg = dict(cfg)
            cfg["env_type"] = override
        return cfg

    tt._get_env_config = routed_env_config
    logger.info("[host-route] env config route installed")


def _install_scope_route() -> None:
    """让 `_resolve_container_task_id` 认落点后缀，并为无后缀调用兜一层槽。

    这一处下去，查 env / cwd / 文件后端都经过它的几个工具（`terminal`、
    `read_file`、`write_file`、`patch`、`search_files`、`execute_code`）全部
    按「会话 × 机器」分叉。后缀由 `_install_task_id_route` 在入口编好，这里
    只负责两件事：带后缀的原样放行 —— 内核的归一化会读 contextvar，并行工作
    线程里会丢，实测并发两个 `execute_code` 时同一个 key 被压成 `default`；
    无后缀的（内部路径）才按槽补一段。
    """
    from tools import terminal_tool as tt

    original = getattr(tt, "_host_route_orig_resolve_task_id", None)
    if original is None:
        original = tt._resolve_container_task_id
        tt._host_route_orig_resolve_task_id = original

    def scoped_resolve(task_id):
        # 插件拼好的落点 key（`<会话>#<机器名>`）已经是最终形态，内核不该再归一化：
        # `_resolve_container_task_id` 的会话/托管分支读 contextvar，并行执行的工作
        # 线程里这些上下文会丢，同一个 key 被压成 `default` —— `_active_environments`
        # 和 `_task_env_overrides` 双双查不到，于是退回 `_create_environment` 报
        # `SSH environment requires ssh_host and ssh_user to be configured`
        # （实测：并发两个 execute_code 时 A 段 0.04s 炸在这里）。
        if _split_routed_key(task_id):
            return str(task_id)
        base = original(task_id)
        slot = _SLOT.get(base)
        if slot is None or slot[0] == LOCAL:
            return base
        suffix = f"#{slot[0]}"
        return base if base.endswith(suffix) else base + suffix

    tt._resolve_container_task_id = scoped_resolve
    logger.info("[host-route] scope route installed")


def _evict_orphan_kernels() -> None:
    """摘掉绑在「已经没有任何槽持有」的 env 上的 kernel。

    `_active_environments` 里没有的 env 就是没人会再用的：换机器后旧 key 下的
    连接被 idle reaper 收掉、同一台改了地址后旧 env 被 pop，kernel 却还挂着它们 ——
    那个 kernel 一碰就断，必须一起摘。别的会话的 env 仍在表里，不会误伤。

    判据用 env 身份而不是 key：kernel key 里的 `task_env_id` 与槽 key 是两个口径
    （`code_execution_tool:682` 传原始 `task_id`，槽 key 过了
    `_resolve_container_task_id`），拿 key 比永远对不上（实测踩过两轮）。
    「这个 env 还有没有槽在用」没有口径问题。
    """
    from tools import terminal_tool as tt
    from tools.code_kernel_remote import _REGISTRY, _REMOTE_KERNELS

    with tt._env_lock:
        alive = {id(env) for env in tt._active_environments.values()}
    with _REGISTRY.lock:
        doomed = [
            (key_tuple, kernel)
            for key_tuple, kernel in _REMOTE_KERNELS.items()
            if id(kernel.env) not in alive
        ]
    for key_tuple, kernel in doomed:
        _REGISTRY.discard(key_tuple, kernel)
    if doomed:
        logger.info("[host-route] evicted %d orphan remote kernel(s)", len(doomed))


def _install_code_route() -> None:
    """`execute_code` 按会话槽决定走本地 kernel 还是远程 RPC。

    它没有 `_acquire_env`：槽里的 env 由 `pre_tool_hook` 的 `_route_slot` 摆好，这里只把
    本次调用的 env_type 覆盖值压进 contextvar，让 `execute_code` 内部读到 `ssh`。
    """
    from tools import code_execution_tool as cet

    original = getattr(cet, "_host_route_orig_execute_code", None)
    if original is None:
        original = cet.execute_code
        cet._host_route_orig_execute_code = original

    def routed_execute_code(code, task_id=None, *args, **kwargs):
        # 落点优先从 `task_id` 的后缀读（入口 `routed_handler` 编进去的）：
        # 每次调用各带各的，并发不互相覆盖。没有后缀的（本地调用）才回退到会话槽。
        routed = _split_routed_key(task_id)
        if routed is not None:
            remote = routed[1] != LOCAL
            scoped = str(task_id)
        else:
            base = _slot_key(task_id)
            slot = _SLOT.get(base)
            remote = bool(slot) and slot[0] != LOCAL
            if remote:
                suffix = f"#{slot[0]}"
                # 用这次读到的 `slot` 拼，不再重查 `_SLOT`：并发时槽可能已经被另一个
                # 调用改掉，重查会把两条连接算到同一个 key 上。
                scoped = base if base.endswith(suffix) else base + suffix
            else:
                scoped = task_id
        logger.info(
            "[host-route] code route: task=%r routed=%r scoped=%r",
            task_id, routed, scoped,
        )
        token = _ENV_OVERRIDE.set("ssh" if remote else None)
        try:
            return original(code, scoped, *args, **kwargs)
        finally:
            _ENV_OVERRIDE.reset(token)

    cet.execute_code = routed_execute_code
    logger.info("[host-route] execute_code route installed")


#: 真原始 handler。reload 时以它为基重新包，链上永远只有一层。
_ROUTE_ORIG_HANDLERS: dict[str, Any] = {}


def _install_task_id_route() -> None:
    """把本次调用的机器名编进 `task_id`，执行侧不再读会话槽。

    `execute_code` 的签名不收 `host`，`registry._kwargs_accepted_by` 按签名窄化
    参数时把它丢了；`args` 是它唯一还在的完整体（schema 里 host 必填）。
    文件工具的 handler 本来就吃 `(args, **kw)`，`kw["task_id"]` 是内核注入的
    —— 两边都能在这一层把落点编进去。

    为什么必须编：会话槽 `_SLOT` 每会话一格，两个 host 并发时先到的调用会读到
    后到的机器名（实测：A 段 `slot=pc241` 却算出 `#7840h`，去连了别人的机器，
    报 `SSH environment requires ssh_host and ssh_user`）。
    """
    from tools.registry import registry

    installed = 0
    # 六个 routed 工具都要编 —— `ROUTED_ORDER` 正好是「并行集合 + terminal」，
    # 与 `_install_schema` 的遍历范围天然一致，不会一边加了工具另一边漏。
    for name in ROUTED_ORDER:
        entry = registry.get_entry(name)
        if entry is None:
            continue
        base_handler = _ROUTE_ORIG_HANDLERS.get(name) or entry.handler
        _ROUTE_ORIG_HANDLERS[name] = base_handler

        def routed(args, _base=base_handler, **kwargs):
            host = str((args or {}).get(HOST_FIELD) or "").strip()
            if host and host in allowed_names():
                # 每个调用都带后缀，`local` 也不例外：无后缀会退回「会话默认
                # 环境」，而那个 key 的 plan 可能已被同批远端调用改成 ssh ——
                # 本地读会真的去连远端（实测 7840h + local 同批，local 读到了
                # 7840h 的 machine-id）。先剥掉可能已存在的后缀，重复包装不叠号。
                routed_key = _split_routed_key(kwargs.get("task_id"))
                base = routed_key[0] if routed_key else kwargs.get("task_id")
                kwargs["task_id"] = f"{_slot_key(base)}#{host}"
            return _base(args, **kwargs)

        entry.handler = routed
        installed += 1
    logger.info("[host-route] task_id route installed on %d tools", installed)


# ---------------------------------------------------------------- schema + dispatch


def _original_overrides(name: str, original: Any) -> dict:
    """原有 override 的返回值；它自己炸了就当作没有。"""
    if original is None:
        return {}
    try:
        return original() or {}
    except Exception as exc:  # noqa: BLE001 - 原有覆盖坏了不该连坐
        logger.warning("[host-route] %s 原有 schema override 出错，忽略: %s", name, exc)
        return {}


def _served_schema(name: str, original: Any) -> Any:
    """构造「下发给模型那一份」的 builder：源头 schema + 原有 override + host。

    **为什么改这一份而不是 `entry.schema`**：`required` 才是模型调用时的硬约束 ——
    实测 `kb_query` 全程 0 次漏填，而只写在描述里的 `host` 漏了 12 次
    （`host missing, blocked`，2026-12-02 22:42–23:42）。但 `entry.schema` 是全局
    对象，插件禁用后没人还原，改源头会留下「必填但没人管」的残骸。
    `dynamic_schema_overrides` 是内核留的正规口子：`_definition()` 派生时
    `{**entry.schema, **overrides}`，只影响下发的那一份。

    校验侧同样吃这一份：`arg_validation.check_tool_args()` 一旦在源头判出未知参数，
    就会回退到 `_served_parameters()` 重新判定，所以 `host` 不会被判 unknown。
    """

    def build() -> dict:
        from tools.registry import registry

        entry = registry.get_entry(name)
        extra = _original_overrides(name, original)
        params = dict((entry.schema.get("parameters") if entry else None) or {})
        if isinstance(extra.get("parameters"), dict):
            params.update(extra["parameters"])
        params["properties"] = {
            **(params.get("properties") or {}),
            HOST_FIELD: HOST_SCHEMA,
        }
        _ensure_required(params, HOST_FIELD)
        return {**extra, "parameters": params}

    return build


def _restore_source(entry: Any) -> None:
    """确保注册表源头没有本插件留下的痕迹（旧版本曾直接改 `entry.schema`）。"""
    schema = getattr(entry, "schema", None)
    if not isinstance(schema, dict):
        return
    params = schema.get("parameters")
    if isinstance(params, dict):
        properties = params.get("properties")
        if isinstance(properties, dict):
            properties.pop(HOST_FIELD, None)
        if isinstance(params.get("required"), list):
            params["required"] = [r for r in params["required"] if r != HOST_FIELD]
    if isinstance(schema.get("description"), str):
        schema["description"] = _strip_legacy_hint(schema["description"])


def _install_schema() -> None:
    """给执行类工具装上 `host`：模型看得见、校验认、漏填会被拒。

    契约看的是「装完之后」的状态，与加载历史无关：源头没有 host 痕迹，下发那份有。
    所以每次先 `_restore_source()` —— 它同时把旧版本留下的痕迹一并归位。

    重复安装安全：每次基于 `_host_route_original`（真原始覆盖）重新包，
    reload 多少次都只叠一层。
    """
    from tools.registry import registry

    installed = 0
    for name in ROUTED:
        entry = registry.get_entry(name)
        if entry is None:
            continue
        _restore_source(entry)
        current = entry.dynamic_schema_overrides
        base = getattr(current, "_host_route_original", current)
        builder = _served_schema(name, base)
        builder._host_route_original = base  # type: ignore[attr-defined]
        entry.dynamic_schema_overrides = builder
        installed += 1
    logger.info("[host-route] schema installed on %d tools", installed)


def pre_tool_hook(tool_name: str = "", args: dict | None = None, task_id: str = "", **_: Any) -> dict | None:
    """`pre_tool_call` 门禁：校验 host、摆好会话槽；参数原样不动。

    为什么走 hook 而不是 patch ``ToolRegistry.dispatch``：`hermes-kb` 的 schema
    guard 每次重载都从「最初的 original」重新包装，会把链上任何中间层挖掉
    （``_resolve_original`` 的 ``_innermost``）。hook 是独立链路，不会被它覆盖。

    ``host`` 留在 ``args`` 里不剥 —— 六个 routed 工具的 handler 都是 ``args.get(...)``
    逐个取参，多出来的键不看；留着还能让审批快照与执行 args 始终相等。
    """
    if tool_name not in ROUTED:
        return None
    if not isinstance(args, dict):
        return None

    try:
        raw = args.get(HOST_FIELD)
        if raw is None:
            logger.info("[host-route] host missing, blocked tool=%s", tool_name)
            return {
                "action": "block",
                "message": (
                    f"[host 必填] 工具 `{tool_name}` 缺 `host`，这次调用被拦下了。\n"
                    f"补上再试：\n{_host_menu()}"
                ),
            }
        host = str(raw).strip()
        if host not in allowed_names():
            logger.info("[host-route] unknown host %r, blocked tool=%s", host, tool_name)
            return {
                "action": "block",
                "message": (
                    f"[host 不认识] `{host}` 不在可选范围里，这次调用被拦下了。\n"
                    f"改成下面之一再试：\n{_host_menu()}"
                ),
            }

        # 路由失败**一律 block**，没有 fail-open：
        # `_ensure_env` 连不上时抛 `EnvironmentConnectionError`，它是 RuntimeError 而非
        # OSError，早先只 catch (LookupError, OSError, TimeoutError) 抓不住，落进下面的
        # 兜底放行；工具随后发现槽是空的，就自建了一个**本地**环境 —— 远端挂掉时命令
        # 会静默跑在服务器上（实测：host="dead-probe" 返回的是 hermes 的主机名）。
        # 「静默跑错机器」比「调用失败」危险得多，所以这里宁可全部拦下。
        try:
            _route_slot(task_id, host)
        except _CONNECTION_FAILURES as exc:  # 配置不全 / 连不上
            logger.warning("[host-route] slot routing failed for %s: %s", host, exc)
            return {
                "action": "block",
                "message": (
                    f"[{host} 连不上] {_connect_reason(exc)}"
                    f"（{_host_endpoint(host)}），这次调用没有执行。\n"
                    f"改成下面之一再试：\n{_host_menu(exclude=host)}"
                ),
            }
        except Exception as exc:  # noqa: BLE001 - 任何路由异常都不能放行
            logger.error(
                "[host-route] slot routing error for %s, blocked: %r",
                host,
                exc,
                exc_info=True,
            )
            return {
                "action": "block",
                "message": (
                    f"[{host} 路由失败] {type(exc).__name__}: {exc}\n"
                    f"这次调用没有执行 —— 放行会让命令跑在错误的机器上。\n"
                    f"改成下面之一再试：\n{_host_menu(exclude=host)}"
                ),
            }
    except Exception as exc:  # noqa: BLE001 - fail-open：门禁自身出错绝不能拖垮无关调用
        logger.warning("[host-route] hook skipped (%s): %s", tool_name, exc)
    return None


# ---------------------------------------------------------------- 安装


#: 本插件依赖的内核私有接口。内核升级改名时这些会悄悄变成缺属性，
#: 表现是「工具退回本地」—— 和这轮修的那个 bug 一模一样，所以在 install
#: 第一步逐个点名，缺了就报 error，不让它静默。
KERNEL_CONTRACT: tuple[tuple[str, str], ...] = (
    ("tools.terminal_tool", "_acquire_env"),
    ("tools.terminal_tool", "_resolve_command_cwd"),
    ("tools.terminal_tool", "_resolve_container_task_id"),
    ("tools.terminal_tool", "_active_environments"),
    ("tools.terminal_tool", "_env_lock"),
    ("tools.terminal_tool", "_last_activity"),
    ("tools.terminal_tool", "_get_env_config"),
    ("tools.terminal_tool", "register_task_env_overrides"),
    ("tools.terminal_tool", "clear_task_env_overrides"),
    ("tools.terminal_tool", "clear_session_cwd"),
    ("tools.terminal_tool", "_session_cwd"),
    ("tools.terminal_tool", "_session_cwd_lock"),
    ("tools.file_tools", "_file_ops_cache"),
    ("tools.file_tools", "_file_ops_lock"),
    ("tools.code_execution_tool", "execute_code"),
    ("tools.code_kernel_remote", "_REGISTRY"),
    ("tools.code_kernel_remote", "_REMOTE_KERNELS"),
    # 按 host 放行并行改的就是它：签名一变，补丁会静默失效回到全串行。
    ("agent.tool_dispatch_helpers", "_batch_admission"),
)


def _check_kernel_contract() -> list[str]:
    """逐个点名内核私有接口，返回缺失清单（空 = 都在）。"""
    from importlib import import_module

    missing = [
        f"{module_name}.{attr}"
        for module_name, attr in KERNEL_CONTRACT
        if not hasattr(import_module(module_name), attr)
    ]
    if missing:
        logger.error(
            "[host-route] 内核接口缺失，host 路由会静默失效（工具退回本地）: %s",
            ", ".join(missing),
        )
    return missing


def _drop_legacy_file_patch() -> None:
    """旧版给文件工具单独打过 `_get_file_ops` 补丁，换槽路由后要撤掉。

    热重载不会回滚模块属性：旧闭包若留着，它会调已删掉的 `_ensure_ops`。
    """
    from tools import file_tools

    original = getattr(file_tools, "_host_route_orig_file_ops", None)
    if original is not None:
        file_tools._get_file_ops = original
        del file_tools._host_route_orig_file_ops
        logger.info("[host-route] legacy file patch removed")


def _call_host(tool_call: Any) -> str | None:
    """原始调用里的 host（已校验在册）；不在 `HOST_SCOPED_TOOLS` 里的工具连解析都省了。

    未在册的名字返回 None 而不是原样放行：规划器跑在 hook 之前，拼错的 host
    也会走到这里，给它铸作用域等于凭空放宽并行段。
    """
    if getattr(tool_call.function, "name", "") not in HOST_SCOPED_TOOLS:
        return None
    try:
        args = json.loads(tool_call.function.arguments)
    except (TypeError, ValueError):
        return None
    host = args.get(HOST_FIELD) if isinstance(args, dict) else None
    if not isinstance(host, str) or not host.strip():
        return None
    host = host.strip()
    return host if host in allowed_names() else None


_LOCAL_ADDRESSES: frozenset[str] | None = None


def _local_addresses() -> frozenset[str]:
    """本机地址集合，算一次就缓存。

    并行判定是热路径，每次调用都去解析主机名太贵；容器生命周期内地址不变。
    """
    global _LOCAL_ADDRESSES
    if _LOCAL_ADDRESSES is None:
        addrs = {"127.0.0.1", "::1"}
        try:
            addrs.update(socket.gethostbyname_ex(socket.gethostname())[2])
        except OSError:
            pass
        _LOCAL_ADDRESSES = frozenset(addrs)
    return _LOCAL_ADDRESSES


def _is_local_host(host: str) -> bool:
    """这个名字是不是也指向本机。

    `local` 是约定名；`hermes` 这类写在 hosts.json 里、连的却是自己地址的条目
    也算 —— 它们读写同一份文件系统，并行判定必须当成一台机器，否则「同路径跨
    两台机器」看起来不冲突，实际在抢同一个文件。
    """
    if host == LOCAL:
        return True
    if host == socket.gethostname():
        return True
    target = str((_spec(host) or {}).get("host") or "")
    return bool(target) and target in _local_addresses()


def _host_scope(host: str) -> Path:
    """把 host 名铸成一条虚拟路径，交给内核已有的重叠检测。

    指向本机的别名统一归到 `LOCAL` 那一段：它们之间要判冲突。
    """
    return Path("/hermes-host") / (LOCAL if _is_local_host(host) else host)


def _host_scope_path(host: str, path: Path) -> Path:
    """把 host 铸进一条作用域路径：`/hermes-host/<host>/<原路径>`。

    `_paths_overlap` 比对的是 path parts 的前缀，host 落在第二段 ——
    不同机器在第二段就分叉，同机器的仍按原子树判包含关系。
    """
    rest = path.relative_to(path.anchor) if path.anchor else path
    return _host_scope(host) / rest


def _install_parallel_by_host() -> None:
    """把 host 维度补进内核的并行判定。

    内核用两条规则判并行，都看不见 host：`_PARALLEL_SAFE_TOOLS` 按**工具名**
    （`execute_code` 因此被整类排除），`_PATH_SCOPED_TOOLS` 按**文件路径**
    （同一路径跨两台机器因此被判成冲突）。

    修法只有一处：把 host 铸成虚拟路径的前缀，交给内核已有的重叠检测 ——

    * 原判定为 barrier（`execute_code`）→ 给一个 `/hermes-host/<host>` 作用域；
    * 原判定给了路径（四个文件工具）→ 每条路径前面加 `/hermes-host/<host>`。

    不同 host 在第二段就分叉，内核自然让它们进同一并行段；同 host 仍按原子树
    比较，写者与重叠者照旧串行。`local` 不铸：真实路径直接比，与铸了前缀的
    远端路径同样不重叠。

    重复安装只重包一层：原始判定函数记在模块上，热重载时取回来接着用。
    """
    from agent import tool_dispatch_helpers as tdh

    original = getattr(tdh, "_host_route_original_admission", None)
    if original is None:
        original = tdh._batch_admission
        tdh._host_route_original_admission = original

    def admission(tool_call: Any, execution_cwd: Any = None) -> Any:
        decided = original(tool_call, execution_cwd)
        host = _call_host(tool_call)
        if decided is None:
            if host is None:
                return None
            return tool_call.function.name, [_host_scope(host)], True
        name, scoped_paths, is_writer = decided
        if not scoped_paths or host is None or _is_local_host(host):
            return decided
        return name, [_host_scope_path(host, p) for p in scoped_paths], is_writer

    tdh._batch_admission = admission


def install(ctx: Any = None) -> None:
    """幂等安装。热重载时只重包一层，不会套娃。

    hook 注册由调用方传 ``ctx`` 时一并做 —— 插件重载后旧 hook 随旧实例一起失效，
    这里重新注册一次就是当前这一版。
    """
    logger.warning(
        "[host-route] install from %s (mtime=%s)",
        __file__,
        os.stat(__file__).st_mtime,
    )
    # 内核缺接口时也要进汇总：单靠内部 logger.error，`partial install` 里看不到它，
    # 读日志的人会以为装全了。
    errors: list[str] = _check_kernel_contract()
    for step, fn in (
        ("legacy", _drop_legacy_file_patch),
        ("env", _install_env_route),
        ("cwd", _install_cwd_route),
        ("env_config", _install_env_config_route),
        ("scope", _install_scope_route),
        ("code", _install_code_route),
        ("task_id", _install_task_id_route),
        ("parallel", _install_parallel_by_host),
        ("schema", _install_schema),
    ):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - 一步坏不至于全废
            logger.warning("[host-route] install %s failed: %s", step, exc)
            errors.append(f"{step}: {exc}")

    if ctx is not None:
        try:
            ctx.register_hook("pre_tool_call", pre_tool_hook)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[host-route] hook registration failed: %s", exc)
            errors.append(f"hook: {exc}")

    if errors:
        logger.warning("[host-route] partial install: %s", "; ".join(errors))
