# hermes-backend-switch

把**当前这一个会话**的执行后端整台切到另一台机器，切回来不用重启 Hermes。

写给 [Hermes Agent](https://github.com/NousResearch/hermes-agent) 的插件。

---

## 解决什么问题

Hermes 的 terminal 后端由 `config.yaml` 的 `terminal.backend` 决定，是**进程级**配置：

- 想切到 SSH 主机 → 改配置 → 重启网关 → **所有会话一起变**
- 想切回来 → 再来一遍

但实际情况往往是：这个对话要动远端那台机器，下个对话只想在本地干活。进程级粒度太粗。

这个插件把粒度降到**会话级**：

```
对话 A ──switch_backend(to="devbox")──▶ devbox
对话 B ─────────────────────────────▶ local
```

A 的 `terminal`、文件工具、`execute_code` 全在 devbox 上跑；B 一点不受影响。**新会话永远从 local 开始**，不会莫名其妙继承别人的环境。

---

## 它搬了什么

| 跟随切换 | 不跟随 |
|---|---|
| `terminal`（含 background 进程） | `web_search` / `web_extract` |
| `read_file` / `write_file` / `patch` | `browser_*` |
| `search_files` | `search_knowledge` / `read_knowledge` |
| `execute_code` | `hindsight_*` / `vision_analyze` |
| | `image_generate` / `text_to_speech` |

判据只有一条：**工具读不读 `_get_env_config()` 或会话环境槽**。

```bash
grep -rn "_get_env_config(" --include="*.py" tools/ agent/ hermes_cli/
```

命中就跟，没命中就不跟。这条比记清单可靠——上游加工具时清单会过期，grep 不会。

---

## 安装

```bash
git clone https://github.com/<you>/hermes-backend-switch.git
cp -r hermes-backend-switch/backend-switch ~/.hermes/plugins/
cp ~/.hermes/plugins/backend-switch/hosts.example.json \
   ~/.hermes/plugins/backend-switch/hosts.json
```

编辑 `hosts.json`，填你自己的机器，然后重启网关：

```bash
systemctl --user restart hermes-gateway
```

插件在网关启动时加载，改完代码也要重启才生效。

---

## 配置

`~/.hermes/plugins/backend-switch/hosts.json`：

```json
{
  "hosts": {
    "devbox": {
      "host": "192.0.2.10",
      "user": "you",
      "port": 22,
      "key": "",
      "remote_cwd": "/home/you",
      "note": "开发机"
    }
  }
}
```

| 字段 | 说明 |
|---|---|
| `host` | IP 或主机名 |
| `user` | SSH 用户名 |
| `port` | SSH 端口，默认 22 |
| `key` | 私钥路径；**留空则走系统默认密钥 / ssh-agent** |
| `remote_cwd` | 切过去之后的初始工作目录 |
| `note` | 只给人看，会出现在 `status` 里 |

**`hosts.json` 已进 `.gitignore`**——它有你的内网地址和用户名，别提交。

---

## 用法

```python
switch_backend(to="status")    # 现在在哪台、有哪些可选
switch_backend(to="devbox")    # 切过去
switch_backend(to="local")     # 切回本地
```

切换返回里有个 `degraded` 数组，列出目标机缺什么：

```json
{
  "ok": true,
  "backend": "devbox",
  "platform": "Linux",
  "cwd": "/home/you",
  "degraded": ["execute_code"]
}
```

`degraded` 非空意味着：目标机没有 `python3`（`execute_code` 不可用）或没有 `rg`（`search_files` 不可用）。其余工具照常。

---

## 前置条件

- 目标机开 SSH，**能免密登录**（密钥或 ssh-agent）
- 目标机有 `bash`
- Windows 目标机也行：走 Git Bash / MSYS，路径写成 `/c/Users/...`（实测过）
- Hermes 侧无额外依赖，纯标准库

切换前会探一次远端，连不上就不切，返回 `ok: false`，会话状态不变。

---

## 原理

Hermes 本来就把执行环境按会话缓存在 `_active_environments` 里，所以这里不需要造轮子，只用三笔：

**一、切换** —— 按会话算出环境槽的键（`_resolve_container_task_id`，和 terminal 自己用的是同一个函数），往里放一个连好线的 `SSHEnvironment`，再把会话 cwd 指到远端。旧的 env 关掉。

**二、切回** —— 把槽弹掉、清 cwd 和文件缓存。下一次调用找不到槽，自然回落 `local`，不需要额外标记。

**三、`execute_code` 的补丁** —— 这是个坑。`execute_code` 靠 `config["env_type"]` 分流：`local` 进本地 session kernel，其余走远端。但那个 config 是**进程级**的（读 `TERMINAL_ENV`），插件只换了环境槽，它还是 `local`——于是 `terminal` 在远端跑，`execute_code` 还在本地。

补法是给 `_get_env_config()` 加一层**会话视图**：

```python
def _overlaid():
    config = original()              # 先拿进程级配置
    hit = current_remote()           # 这个会话切走了吗
    if hit is None:
        return config                # 没切走 → 一字不改
    env, state = hit
    return remote_config(config, ssh_spec_of(env), state["cwd"])
```

三条设计约束：

- **失败即透传**：认不出会话、拿不到 SSH 参数、内核缺符号——条条退回原行为。补丁坏了最差是「没效果」，不会拦死任何调用。
- **幂等靠重包，不靠 flag**：每次安装都从记下的真原方法重包一层，直接替换而非套娃，层数恒为 1。用布尔 flag 早退的话，热重载后旧闭包会继续服役，改了代码也静默不生效。
- **状态挂在 env 对象上**：唯一的真相是环境对象自己的属性，插件不另存一份。

---

## 已知限制

**依赖 Hermes 私有符号**。`_active_environments`、`_resolve_container_task_id`、`_get_env_config` 都不是公开 API，上游重构就得跟着改。这是插件层方案的固有代价——不改内核源码，就得贴着内核私有结构走。

**只支持 SSH**，不支持 docker / modal / daytona。

**子代理未实测**。`delegate_task` 的子会话按内核注释继承同一个 session key，理论上会落到同一台远端，但没有真跑过验证。

**会话闲置会被回收**。Hermes 的 reaper 会清理不活跃的环境，切过去很久不动，回来时需要重新切一次。

**多用户部署是提权面**。谁能调这个工具，谁就能在 `hosts.json` 列出的机器上以该用户身份执行任意命令。插件本身不做调用方鉴权，它信任 Hermes 的工具权限体系。

---

## 测试

```bash
python3 tests/test_overlay.py
```

7 项，全用替身模块搭的假内核，不碰真 Hermes：

```
1 未切换 -> local
2 别的会话切走，不串味
3 当前会话切走 -> ssh + 参数齐
4 切回 -> local
5 连装三次：换新闭包、仍一层、原方法未动
6 重装后行为不变
7 内核缺符号 -> 透传不崩
```

---

## License

MIT
