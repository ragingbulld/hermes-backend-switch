# Security

## 这个插件会做什么

它把你的 Hermes 会话连接到一台你指定的 SSH 主机，并在那台机器上执行命令、读写文件、跑 Python。

**它不存储密码**。认证走你系统里已有的 SSH 配置（`~/.ssh/config`、默认密钥、ssh-agent）。

## 报告问题

如果发现安全问题，请开一个 private security advisory，不要开公开 issue。

## 提 issue / 贴日志前请先脱敏

这些内容不要出现在 issue、PR 或截图里：

- 内网 IP、主机名、用户名
- `hosts.json` 的真实内容（它本来就进了 `.gitignore`）
- SSH 私钥、token、密码
- `~/.hermes/logs/backend_switch.jsonl` 里的完整行（含远端路径和目标机信息）
- 会话 ID

贴配置时用 `hosts.example.json` 的结构，把值换掉。

## 权限边界

`switch_backend` 能把一个会话的执行环境搬到任意一台 `hosts.json` 里列出的机器上。也就是说：

- **谁能调用这个工具，谁就能在那台机器上以该用户身份执行任意命令**
- 在多用户 / 多会话的 Hermes 部署里，这是提权面

如果 Hermes 不只你一个人用，请把这个工具限制在可信会话里（插件本身不做调用方鉴权，它信任 Hermes 的工具权限体系）。
