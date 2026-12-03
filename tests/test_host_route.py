"""host-route 插件的纯函数测试 —— 不碰 gateway，不需要 SSH。

跑法（在插件目录下）：

    python3 -m unittest discover -s tests -v

覆盖的是「改坏了会静默退回本地」的那几个纯逻辑：hosts 读取、指纹、
schema 注入。真正的端到端（terminal/文件工具走远端）要真实 gateway，
不在这里。
"""

from __future__ import annotations

import copy
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
#: 仓库里 tests/ 与插件目录并列；装进 ~/.hermes/plugins/ 时 tests/ 也在插件里。
PLUGIN_DIR = _ROOT / "host-route" if (_ROOT / "host-route").is_dir() else _ROOT
PACKAGE = "host_route_under_test"

#: 内核契约那组测试要看 tools.* 模块；在 hermes 运行环境里跑才有意义。
HERMES_LIB = Path("/usr/local/lib/hermes-agent")
if HERMES_LIB.is_dir() and str(HERMES_LIB) not in sys.path:
    sys.path.insert(0, str(HERMES_LIB))


def _load_package():
    """把插件目录当包加载（相对导入才走得通）。"""
    if PACKAGE in sys.modules:
        return sys.modules[PACKAGE]
    spec = importlib.util.spec_from_file_location(
        PACKAGE,
        PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = module
    spec.loader.exec_module(module)
    return module


_load_package()
from host_route_under_test import hosts as host_config  # noqa: E402
from host_route_under_test import host_route  # noqa: E402


class HostLabelsTest(unittest.TestCase):
    def test_os_aliases(self):
        for raw, want in (
            ("windows", "Windows"), ("win", "Windows"), ("win32", "Windows"),
            ("linux", "Linux"), ("Linux", "Linux"),
            ("macos", "macOS"), ("mac", "macOS"), ("darwin", "macOS"), ("Darwin", "macOS"),
        ):
            self.assertEqual(host_config.os_label({"os": raw}), want, raw)

    def test_os_unknown_passthrough(self):
        self.assertEqual(host_config.os_label({"os": "freebsd"}), "freebsd")

    def test_os_missing(self):
        self.assertEqual(host_config.os_label({}), "")

    def test_tags_join(self):
        self.assertEqual(
            host_config.host_tags({"note": "我的电脑", "os": "windows"}), "我的电脑，Windows"
        )
        self.assertEqual(host_config.host_tags({"note": "我的电脑"}, " · "), "我的电脑")
        self.assertEqual(host_config.host_tags({"os": "linux"}), "Linux")
        self.assertEqual(host_config.host_tags({}), "")


class LoadHostsTest(unittest.TestCase):
    def test_reads_config_file(self):
        target = Path(__file__).resolve().parent / "_tmp_hosts.json"
        target.write_text(
            '{"hosts": {"devbox": {"host": "192.0.2.10", "user": "devuser"}}}',
            encoding="utf-8",
        )
        try:
            with patch.object(host_config, "CONFIG_PATH", target):
                host_config._load_hosts_cached.cache_clear()
                self.assertIn("devbox", host_config.load_hosts())
        finally:
            target.unlink(missing_ok=True)
            host_config._load_hosts_cached.cache_clear()

    def test_missing_file_is_empty(self):
        with patch.object(host_config, "CONFIG_PATH", Path("/nonexistent/hosts.json")):
            host_config._load_hosts_cached.cache_clear()
            self.assertEqual(host_config.load_hosts(), {})
        host_config._load_hosts_cached.cache_clear()

    def test_malformed_file_is_empty(self):
        target = Path(__file__).resolve().parent / "_tmp_bad_hosts.json"
        target.write_text("{not json", encoding="utf-8")
        try:
            with patch.object(host_config, "CONFIG_PATH", target):
                host_config._load_hosts_cached.cache_clear()
                self.assertEqual(host_config.load_hosts(), {})
        finally:
            target.unlink(missing_ok=True)
            host_config._load_hosts_cached.cache_clear()

    def test_mtime_cache_serves_same_object(self):
        target = Path(__file__).resolve().parent / "_tmp_hosts.json"
        target.write_text(
            '{"hosts": {"devbox": {"host": "192.0.2.10", "user": "devuser"}}}',
            encoding="utf-8",
        )
        try:
            with patch.object(host_config, "CONFIG_PATH", target):
                host_config._load_hosts_cached.cache_clear()
                self.assertIs(host_config.load_hosts(), host_config.load_hosts())
        finally:
            target.unlink(missing_ok=True)
            host_config._load_hosts_cached.cache_clear()


SPEC = {
    "host": "192.0.2.241", "port": 22, "user": "devuser",
    "key": "", "remote_cwd": "/c/Users/devuser", "note": "我的电脑", "os": "windows",
}


class FingerprintTest(unittest.TestCase):
    """配置一变指纹就得变 —— 否则槽会继续复用连着旧地址的连接。"""

    def _fp(self, **changes):
        spec = {**SPEC, **changes}
        with patch.object(host_route, "_specs", return_value={"pc241": spec}):
            return host_route._spec_fingerprint("pc241")

    def test_stable_for_same_config(self):
        self.assertEqual(self._fp(), self._fp())

    def test_changes_are_detected(self):
        base = self._fp()
        for field, value in (
            ("host", "192.0.2.99"), ("port", 2222), ("user", "other"),
            ("key", "/home/devuser/.ssh/id_ed25519"), ("remote_cwd", "/home/other"),
        ):
            self.assertNotEqual(base, self._fp(**{field: value}), field)

    def test_display_fields_do_not_matter(self):
        self.assertEqual(self._fp(), self._fp(note="改个备注", os="linux"))


class SchemaInstallTest(unittest.TestCase):
    """`host` 进**下发那份**的 required，注册表源头一个字不动。

    这才是 `kb_query` 从没漏过、而 `host` 漏了 12 次的差别所在：
    `required` 是模型调用时的硬约束，description 里一句话不是。
    源头保持干净则是为了插件禁用后不留残骸。
    """

    def setUp(self):
        if not KernelContractTest._kernel_available():
            self.skipTest("需要 hermes 运行环境")
        from tools.registry import registry

        self.registry = registry
        host_route._install_schema()

    @staticmethod
    def _served(registry, name):
        return registry.get_definitions([name])[0]["function"]

    def test_host_in_served_schema_but_not_source(self):
        for name in host_route.ROUTED:
            entry = self.registry.get_entry(name)
            served = self._served(self.registry, name)
            source = entry.schema.get("parameters") or {}
            served_params = served.get("parameters") or {}

            self.assertIn("host", served_params.get("properties") or {}, name)
            self.assertIn("host", served_params.get("required") or [], name)
            self.assertNotIn("host", source.get("properties") or {}, name)
            self.assertNotIn("host", source.get("required") or [], name)

    def test_original_override_preserved(self):
        """read_file / patch 原本就有 dynamic_schema_overrides，不能被顶掉。"""
        entry = self.registry.get_entry("patch")
        wrapped = entry.dynamic_schema_overrides
        self.assertIsNotNone(getattr(wrapped, "_host_route_original", None))

    def test_description_carries_no_legacy_hint(self):
        """描述里不再喊必填 —— `required` 已经在协议层说了。"""
        for name in host_route.ROUTED:
            desc = self._served(self.registry, name).get("description") or ""
            self.assertFalse(desc.startswith(host_route._LEGACY_HINT_PREFIX), name)

    def test_required_has_no_duplicate_host(self):
        host_route._install_schema()
        for name in host_route.ROUTED:
            required = (
                self._served(self.registry, name).get("parameters") or {}
            ).get("required") or []
            self.assertEqual(required.count("host"), 1, name)

    def test_dispatch_accepts_host_in_args(self):
        """带着 host 调 check_tool_args 不该被判 unknown / missing。"""
        from tools.arg_validation import check_tool_args

        entry = self.registry.get_entry("terminal")
        refusal, unknown, _ = check_tool_args(
            entry, {"command": "echo hi", "host": "pc241"}
        )
        self.assertIsNone(refusal)
        self.assertNotIn(host_route.HOST_FIELD, unknown)

    def test_unknown_name_is_actually_flagged(self):
        """反向对照 —— 上面那条本身没有判别力。

        `_closed_parameters()` 遇到 `additionalProperties` 为真、root 用 anyOf/oneOf，
        或 entry 不是 builtin 时直接返回 None，`check_tool_args` 就退化成
        `(None, [], "")`。那种情况下「host 不在 unknown 里」恒成立，测了等于没测。
        必须塞一个真未知参数：它得被判 unknown，`flag_unknown_args` 得写出 `_warning`。
        """
        from tools.arg_validation import check_tool_args, flag_unknown_args

        entry = self.registry.get_entry("terminal")
        refusal, unknown, valid = check_tool_args(
            entry, {"command": "echo hi", "zzz_not_a_param": 1, "host": "pc241"}
        )
        self.assertIsNone(refusal)
        self.assertIn("zzz_not_a_param", unknown)
        self.assertNotIn(host_route.HOST_FIELD, unknown)

        flagged = flag_unknown_args('{"output": "hi"}', "terminal", unknown, valid)
        self.assertIn("_warning", flagged)
        self.assertIn("zzz_not_a_param", flagged)


class KernelContractTest(unittest.TestCase):
    """内核接口清单：缺一个就该报警，不能静默退回本地。"""

    @staticmethod
    def _kernel_available() -> bool:
        try:
            from tools import terminal_tool  # noqa: F401
        except ImportError:
            return False
        return True

    def test_all_present_in_this_env(self):
        if not self._kernel_available():
            self.skipTest("需要 hermes 运行环境")
        self.assertEqual(host_route._check_kernel_contract(), [])

    def test_missing_attribute_is_reported(self):
        if not self._kernel_available():
            self.skipTest("需要 hermes 运行环境")
        with patch.object(
            host_route,
            "KERNEL_CONTRACT",
            (("tools.terminal_tool", "_definitely_not_there"),),
        ):
            self.assertEqual(
                host_route._check_kernel_contract(),
                ["tools.terminal_tool._definitely_not_there"],
            )


# `ForgetCwdTest` 随 `_forget_cwd` 一起下线（2026-12-03）：那套「按路径前缀清
# 会话 cwd 记录」的做法已被 env 标记取代 —— `_install_cwd_route` 认
# `env._host_route_host` 决定 cwd，不再靠删记录。留着三个引用不存在函数的用例，
# 只会让 `unittest discover` 常年红着，训练所有人忽略基线。


class RouteFailureTest(unittest.TestCase):
    """连不上必须拦下 —— 放行一次，命令就会静默跑在本地。

    实测过：`host="dead-probe"`（192.0.2.1，必不通）曾返回 `hermes` 的主机名，
    exit_code 还是 0。根因是 `EnvironmentConnectionError` 继承 RuntimeError 而非
    OSError，旧的 except 抓不住它，掉进兜底 fail-open，内核随后自建了本地环境。
    """

    def setUp(self):
        try:
            from tools.environments.base import EnvironmentConnectionError

            self.conn_error = EnvironmentConnectionError
        except ImportError:
            self.skipTest("需要 hermes 运行环境")

    def _hook(self, exc):
        args = {"command": "hostname", "host": "dead"}
        with patch.object(
            host_route, "allowed_names", return_value={"local", "dead"}
        ), patch.object(host_route, "_route_slot", side_effect=exc):
            return host_route.pre_tool_hook(
                tool_name="terminal", args=args, task_id="test-task"
            )

    def test_connection_error_blocks(self):
        result = self._hook(
            self.conn_error(
                "SSH connection failed: ssh: connect to host 192.0.2.1 port 22: "
                "Connection timed out"
            )
        )
        self.assertEqual(result["action"], "block")
        message = result["message"]
        self.assertIn("连不上", message)
        self.assertIn("连接超时", message)                 # 原始 stderr 翻成人话
        self.assertNotIn("EnvironmentConnectionError", message)  # 不甩内核类名
        self.assertIn('host="local"', message)             # 报错即文档：能直接抄

    def test_connect_reason_translation(self):
        from tools.environments.base import EnvironmentConnectionError

        cases = [
            ("ssh: connect to host x port 22: Connection refused", "端口拒绝连接"),
            ("Permission denied (publickey).", "认证失败"),
            ("No route to host", "网络不可达"),
            ("Could not resolve hostname x", "域名解析失败"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(
                    host_route._connect_reason(EnvironmentConnectionError(raw)), expected
                )

    def test_connect_reason_unknown_stays_readable(self):
        """认不出的原因原样给，但要截断成一行。"""
        reason = host_route._connect_reason(RuntimeError("weird\nsecond line"))
        self.assertEqual(reason, "weird")

    def test_host_endpoint_formats(self):
        with patch.object(
            host_route,
            "_spec",
            return_value={"host": "192.0.2.5", "user": "devuser", "port": 22},
        ):
            self.assertEqual(host_route._host_endpoint("m"), "devuser@192.0.2.5")
        with patch.object(
            host_route,
            "_spec",
            return_value={"host": "192.0.2.5", "user": "devuser", "port": 2222},
        ):
            self.assertEqual(host_route._host_endpoint("m"), "devuser@192.0.2.5:2222")
        with patch.object(host_route, "_spec", return_value=None):
            self.assertEqual(host_route._host_endpoint("ghost"), "ghost")

    def test_menu_excludes_failing_host(self):
        menu = host_route._host_menu(exclude="devbox")
        self.assertNotIn("devbox", menu)
        self.assertIn('host="local"', menu)

    def test_any_routing_error_blocks(self):
        """连不上之外的意外也不能放行 —— 放行的代价是跑错机器。"""
        result = self._hook(RuntimeError("unexpected handshake failure"))
        self.assertEqual(result["action"], "block")
        self.assertIn("路由失败", result["message"])

    def test_oserror_blocks(self):
        result = self._hook(OSError("network unreachable"))
        self.assertEqual(result["action"], "block")

    def test_missing_host_blocks_with_menu(self):
        result = host_route.pre_tool_hook(
            tool_name="terminal", args={"command": "hostname"}, task_id="test-task"
        )
        self.assertEqual(result["action"], "block")
        self.assertIn(host_route.HOST_FIELD, result["message"])


class LegacyHintTest(unittest.TestCase):
    """旧版本钉在描述前的那句只剩「清掉」一个用途。"""

    def test_strip_removes_prefix(self):
        text = f"{host_route._LEGACY_HINT_PREFIX}原始描述"
        self.assertEqual(host_route._strip_legacy_hint(text), "原始描述")

    def test_strip_leaves_text_without_prefix(self):
        self.assertEqual(host_route._strip_legacy_hint("没有前缀的描述"), "没有前缀的描述")

    def test_strip_only_matches_at_start(self):
        """句中提到那几个字不算前缀，一个字都不能动。"""
        text = "这段描述里提到 `host` 必填，但不是开头"
        self.assertEqual(host_route._strip_legacy_hint(text), text)


class SourceRestoreTest(unittest.TestCase):
    """源头归位：旧版本留下的痕迹要被擦掉，别的字段一个不碰。"""

    @staticmethod
    def _entry(schema):
        from types import SimpleNamespace

        return SimpleNamespace(schema=schema)

    def test_removes_host_traces(self):
        entry = self._entry(
            {
                "description": f"{host_route._LEGACY_HINT_PREFIX}原始描述",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}, "host": {"type": "string"}},
                    "required": ["command", "host"],
                },
            }
        )
        host_route._restore_source(entry)
        params = entry.schema["parameters"]
        self.assertNotIn("host", params["properties"])
        self.assertIn("command", params["properties"])
        self.assertEqual(params["required"], ["command"])
        self.assertEqual(entry.schema["description"], "原始描述")

    def test_leaves_clean_schema_alone(self):
        entry = self._entry(
            {"description": "纯描述", "parameters": {"properties": {"path": {}}}}
        )
        host_route._restore_source(entry)
        self.assertEqual(entry.schema["description"], "纯描述")
        self.assertEqual(entry.schema["parameters"]["properties"], {"path": {}})

    def test_idempotent(self):
        entry = self._entry(
            {
                "description": f"{host_route._LEGACY_HINT_PREFIX}X",
                "parameters": {"properties": {"host": {}}, "required": ["host"]},
            }
        )
        host_route._restore_source(entry)
        once = entry.schema["description"]
        host_route._restore_source(entry)
        self.assertEqual(entry.schema["description"], once)
        self.assertEqual(entry.schema["parameters"]["properties"], {})


class HostMenuTest(unittest.TestCase):
    def test_menu_lists_local_and_configured(self):
        with patch.object(
            host_route,
            "_specs",
            return_value={"devbox": {"host": "192.0.2.10", "user": "devuser"}},
        ):
            menu = host_route._host_menu()
        self.assertIn('host="local"', menu)
        self.assertIn('host="devbox"', menu)

    def test_menu_tags_come_from_config(self):
        with patch.object(
            host_route, "_specs", return_value={"box": {"note": "测试机", "os": "windows"}}
        ):
            self.assertIn('host="box"    测试机 · Windows', host_route._host_menu())


if __name__ == "__main__":
    unittest.main()
