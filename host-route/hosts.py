"""hosts.json 的读取与 SSH 环境构造 —— 纯连接层，不持有任何状态。

谁需要连某台机器就来这里要一个环境对象；连接池归 ``host_route`` 管。
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).parent / "hosts.json"
ENV_TIMEOUT = 60

#: 常见写法归一；没收录的原样返回 —— 配置里写什么就显示什么，不猜。
_OS_LABELS = {
    "windows": "Windows", "win": "Windows", "win32": "Windows",
    "linux": "Linux",
    "macos": "macOS", "mac": "macOS", "darwin": "macOS",
}


def os_label(spec: dict[str, Any]) -> str:
    """这台机器跑什么系统。没配就是空串，调用方自己决定省不省这一段。"""
    raw = str(spec.get("os") or "").strip()
    return _OS_LABELS.get(raw.lower(), raw) if raw else ""


def host_tags(spec: dict[str, Any], sep: str = "，") -> str:
    """一台机器的括注：备注 + 系统，缺哪个省哪个。

    提示段读起来像句子（默认「，」），拦截清单求紧凑（传「 · 」）。
    """
    note = str(spec.get("note") or "").strip()
    return sep.join(x for x in (note, os_label(spec)) if x)


def load_hosts() -> dict[str, dict[str, Any]]:
    """读 hosts 白名单。读不到就是空的 —— 不接受任何未配置的机器。

    返回的 dict 只读、可能被多个调用方共享（按 mtime 缓存）。要改配置就改文件，
    mtime 一变缓存自动失效。
    """
    try:
        mtime = CONFIG_PATH.stat().st_mtime_ns
    except OSError as exc:
        logger.warning("[host-route] cannot stat %s: %s", CONFIG_PATH, exc)
        return {}
    return _load_hosts_cached(mtime)


@lru_cache(maxsize=4)
def _load_hosts_cached(mtime: int) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("[host-route] cannot read %s: %s", CONFIG_PATH, exc)
        return {}
    hosts = raw.get("hosts") if isinstance(raw, dict) else None
    if not isinstance(hosts, dict):
        return {}
    return {str(name): spec for name, spec in hosts.items() if isinstance(spec, dict)}


def make_ssh_env(spec: dict[str, Any], cwd: str, timeout: int = ENV_TIMEOUT) -> Any:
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
        logger.debug("[host-route] closing env failed: %s", exc)
