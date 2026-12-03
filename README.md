# hermes-host-route

**每次工具调用自己带 `host`**：`terminal` / `read_file` / `write_file` / `search_files` / `patch` / `execute_code` 都多一个必填参数，`host="local"` 是服务器本机，其他名字来自 `hosts.json`。

写给 [Hermes Agent](https://github.com/NousResearch/hermes-agent) 的插件。

> 仓库名 `hermes-backend-switch` 是历史名。0.2.0 起插件名改为 `host-route`，旧的 `switch_backend` 工具已删除 —— 现在是**按调用**选机器，不再整场会话切走。

---

## 解决什么问题

Hermes 的 terminal 后端由 `config.yaml` 的 `terminal.backend` 决定，是**进程级**配置：改一次要重启网关，所有会话一起变。

但真实用法是同一场对话里左右横跳：

```
这台机器上查日志  →  pc241 上跑构建  →  9950x 上看负载  →  回来继续
```

会话级切换也不够细：一句话里可能既要读本机文件，又要在 Windows 上跑命令。所以粒度降到**调用级**：

```python
terminal(command="uname -a", host="local")
terminal(command="dir", host="pc241")
read_file(path="/var/log/x.log", host="local")
write_file(path="/c/Users/me/a.txt", content="hi", host="pc241")
```

每次调用各带各的落点，互不影响，也不用切回来。

---

## 它搬了什么

| 跟着 `host` 走 | 不动 |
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

命中就跟，没命中就不跟。上游加新工具时清单会过期，grep 不会。

---

## 安装

```bash
git clone https://github.com/ragingbulld/hermes-backend-switch.git
cp -r hermes-backend-switch/host-route ~/.hermes/plugins/
cp ~/.hermes/plugins/host-route/hosts.example.json \
   ~/.hermes/plugins/host-route/hosts.json
```

编辑 `hosts.json`，填你自己的机器，然后启用并重启网关：

```bash
hermes plugins enable host-route
systemctl --user restart hermes-gateway
```

插件在网关启动时加载，改完代码也要重启才生效。

**改 `hosts.json` 不用重启**：机器清单在会话开始时可现读一次，新会话自然带上新机器。

---

## 配置

`~/.hermes/plugins/host-route/hosts.json`：

```json
{
  "hosts": {
    "devbox": {
      "host": "192.0.2.10",
      "user": "devuser",
      "port": 22,
      "key": "",
      "remote_cwd": "/home/devuser",
      "note": "开发机",
      "os": "linux"
    },
    "winbox": {
      "host": "192.0.2.11",
      "user": "devuser",
      "port": 22,
      "key": "~/.ssh/id_ed25519",
      "remote_cwd": "/c/Users/devuser",
      "note": "Windows",
      "os": "windows"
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
| `remote_cwd` | 在该机器上的初始工作目录 |
| `note` | 只给人看，出现在 system prompt 的机器清单和报错菜单里 |
| `os` | 只用于显示（`windows` / `linux` / `macos`，常见别名会归一） |

**`hosts.json` 已进 `.gitignore`** —— 它有你的内网地址和用户名，别提交。

`local` 是内置值，不用配。指向本机的别名（`127.0.0.1`、本机网卡地址、主机名）会按 `local` 处理，避免「以为切走了其实还在本机」。

---

## 用法

模型不查配置也知道有哪些机器：插件会把 `hosts.json` 渲染成 system prompt 的「执行后端」一段，和工具签名里的 `required` 一起下发。

```python
terminal(command="docker ps", host="9950x")
```

`host` 留在 `args` 里**不剥**：六个 routed 工具的 handler 都是 `args.get(...)` 逐个取参，多出来的键不看；留着还能让 terminal 的审批快照与执行参数始终相等。

### 拦什么

三种情况直接 block，命令一条都不会执行：

| 情况 | 返回 |
|---|---|
| 没写 `host` | `[host 必填]` + 可选机器清单 |
| 写了不认识的 `host` | `[host 不认识]` + 可选机器清单 |
| 目标机连不上 / 路由出错 | `[<host> 连不上]` + 人和模型都能看懂的原因 + 清单 |

连不上的原因会翻成人话（`Connection refused` → 端口拒绝连接、`Permission denied` → 认证失败、`Could not resolve hostname` → 域名解析失败），不甩内核类名。

**没有 fail-open。** 路由失败时放行一次，工具会自己建一个**本地**环境，命令就静默跑在服务器上了 —— 实测踩过：`host` 指向一台不通的机器，返回的却是本机主机名，`exit_code` 还是 0。「静默跑错机器」比「调用失败」危险得多。

---

## 原理

内核本来就把执行环境按会话缓存在 `_active_environments` 里，文件后端、cwd、`execute_code` 全都从那里派生。插件不造轮子，只做两件事：

**一、入口**：给六个工具的**下发 schema** 注入 `required` 的 `host`（注册表源头的 schema 一个字不动，插件禁用后不留残骸）；`pre_tool_call` 门禁校验通过后，把 `<会话>#<机器名>` 编进 `task_id`。这是落点的唯一权威，每次调用各带各的。

**二、执行侧**：认这个后缀，把 env / cwd / 文件后端 / kernel 都指到目标机器。

九个安装步骤，前五个是「换机器要跟着换的东西」，后四个是「让并发也看得见 host」：

```
legacy → env → cwd → env_config → scope → code → task_id → parallel → schema
```

几处值得单说的：

- **`execute_code`**：内核按进程级 `TERMINAL_ENV` 决定本地 kernel 还是远程 RPC。插件用 contextvar **只在本次调用内**把它掰成 `ssh`，并让 `_get_env_config()` 认这个覆盖 —— 并发会话读到的仍是全局值。
- **并行判定**：内核用两条规则判并行，都看不见 host（`execute_code` 被整类排除；同一路径跨两台机器被判成冲突）。插件把 host 铸成虚拟路径 `/hermes-host/<host>/<原路径>`，交给内核已有的重叠检测 —— 不同机器在第二段就分叉，同机器仍按原子树判冲突。
- **`terminal` 不参与并行**：它的策略检查写在 `terminal_approval_batch._TerminalSlot.prepare()` 里，并行路径不经过那次 prepare。漏掉审批比多等一次严重得多，所以它只编 `task_id`，不放行并行。
- **幂等**：重复安装只重包一层，原始函数记在模块上，热重载时取回来接着用，不会套娃。

安装第一步会逐个点名依赖的内核私有接口（18 个）。缺哪个就报 `partial install`，不让它静默退回本地。

---

## 前置条件

- 目标机开 SSH，**能免密登录**（密钥或 ssh-agent）
- 目标机有 `bash`
- Windows 目标机也行：走 Git Bash / MSYS，路径写成 `/c/Users/...`（实测过）
- Hermes 侧无额外依赖，纯标准库

---

## 已知限制

**依赖 Hermes 私有符号**。`_active_environments`、`_resolve_container_task_id`、`_get_env_config`、`_batch_admission` 等都不是公开 API，上游重构就得跟着改。这是插件层方案的固有代价 —— 不改内核源码，就得贴着内核私有结构走。安装时的契约检查就是为这个准备的。

**只支持 SSH**，不支持 docker / modal / daytona。

**子代理未实测**。`delegate_task` 的子会话理论上带各自的 `task_id`，但没有真跑过验证。

**会话闲置会被回收**。Hermes 的 reaper 会清理不活跃的环境，隔很久再调同一台机器会重新连一次。

**多用户部署是提权面**。谁能调这些工具，谁就能在 `hosts.json` 列出的机器上以该用户身份执行任意命令。插件本身不做调用方鉴权，它信任 Hermes 的工具权限体系。

---

## 测试

```bash
python3 -m unittest discover -s tests
```

35 项，不碰 gateway、不需要 SSH：hosts 读取与缓存、指纹、菜单、门禁拦截、schema 注入与源头还原、内核契约检查。真跑远端的那部分要真实 gateway，不在这里。

---

## License

MIT
