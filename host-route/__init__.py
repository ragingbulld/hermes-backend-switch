"""按调用指定执行后端。

``terminal`` / ``read_file`` / ``write_file`` / ``search_files`` / ``patch`` /
``execute_code`` 每次调用都带 ``host``；门禁、连接池与路由在 ``host_route`` 里，
本文件只负责把可用机器渲染成 prompt 的一段，并把路由装上去。
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from .hosts import host_tags, load_hosts

logger = logging.getLogger(__name__)

SECTION_ID = "host-route.hosts"


def _hosts_section(_session: Mapping[str, Any]) -> str:
    """把 hosts.json 现成渲染成一小段：有哪些机器、备注、默认 cwd。

    会话开始时求值一次，core 逐字冻结进 prompt —— 改 hosts.json 不用重载插件，
    下一个新会话自然带上新机器。没有机器时返回空串，core 会整段跳过。
    """
    hosts = load_hosts()
    if not hosts:
        return ""
    # 工具名从 ROUTED 同源生成，改路由清单时提示词自动跟上；import 坏了才退回字面量。
    try:
        from .host_route import ROUTED_ORDER

        tools = " / ".join(f"`{name}`" for name in ROUTED_ORDER)
        count = len(ROUTED_ORDER)
    except Exception:  # noqa: BLE001 - 提示词不能因为路由模块坏了就整体消失
        tools = "`terminal` / `read_file` / `write_file` / `search_files` / `patch` / `execute_code`"
        count = 6
    lines = [
        "## 执行后端",
        f"{tools} 这 {count} 个工具的 `host`：`local` = 服务器本机，其余 = 下列机器名。",
        "",
    ]
    for name, spec in sorted(hosts.items()):
        tags = host_tags(spec)
        target = f"{spec.get('user')}@{spec.get('host')}"
        cwd = spec.get("remote_cwd")
        head = f"- {name}" + (f"（{tags}）" if tags else "")
        lines.append(f"{head}：{target}" + (f"，cwd `{cwd}`" if cwd else ""))
    lines += [
        "",
        "`process_manage` 不带 `host`：它按 `session_id` 找进程，机器已记在进程上。",
    ]
    return "\n".join(lines)


def register(ctx: Any) -> None:
    # 机器清单冻进新会话 prompt：模型不查也知道能写哪些 host、那台是干嘛的。
    try:
        ctx.register_system_prompt_section(SECTION_ID, _hosts_section, position="after_memory")
    except Exception as exc:      # 已注册（热重载）/ 宿主不收：都不该拖垮路由安装
        logger.warning("[host-route] prompt section skipped: %s", exc)
    try:
        from . import host_route

        host_route.install(ctx)
    except Exception as exc:  # 路由装不上不该拖垮整个插件
        logger.warning("[host-route] host route install failed: %s", exc)
