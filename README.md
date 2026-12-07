# AgentDeck

**自托管 AI 编程与运维遥控台：零依赖 Go Web PTY 网关（0.13ms 级回显） + 独立 CGroup 持久化 `tmux` + 飞书长连接远程遥控（免公网 IP）。**

[English README](./README_EN.md)

---

## 为什么做 AgentDeck？

在日常重度使用 **Codex CLI / Claude Code / OpenCode / AGY** 等终端 AI Agent 时，经常遇到几个工程痛点：
1. **离开电脑就没法管**：任务跑到一半卡在确认弹窗，或者出门路上突然想让 Agent 查个 Bug、跑个测试，手机上敲 SSH 体验极差。
2. **公网暴露风险高**：为了远程连本机，要么买公网服务器配穿透，要么开放高危端口。
3. **Web 终端卡顿、断网丢现场**：Python 转发 PTY 受 GIL 拖累，且 Web 服务重启会把子进程里的 `tmux` 一锅端；TUI 应用还会劫持浏览器滚轮与划词复制。

**AgentDeck** 用极简、零外部依赖的工程架构一次解决这些问题：
- **零依赖原生 Go PTY 网关（`gateway/`）**：纯 Go 标准库实现 RFC 6455 WebSocket + Linux `/dev/ptmx` PTY 桥接，实测本地回显延迟约 **0.13ms**；内置 ANSI 鼠标追踪序列剥离，让 Codex / Claude Code 在浏览器 `xterm.js` 里依然可以顺畅滚轮翻页和划词复制。
- **独立 CGroup 持久化 `tmux`**：`tmux` 作为独立 systemd 用户服务运行，Web 网关或桥接重启**不会**杀掉正在跑的 AI 会话，重连后自动回放 4000 行历史缓冲。
- **飞书 WebSocket 长连接遥控（`bridge/`）**：基于飞书官方 `lark-cli event consume` 长连接，**无需公网 IP、无需配置 Webhook 回调域名**，国内网络直连；严格 `open_id` 白名单校验；支持图片上传自动传给 Agent 分析、UTF-8 多行指令安全粘贴（`load-buffer` + `paste-buffer`）、以及 `/key` / `/esc` 远程按交互键跳过 TUI 弹窗。

---

## 架构概览

```mermaid
flowchart LR
    Phone["📱 飞书 App（私聊 / 群 @机器人）"] <-->|"WebSocket 长连接（免公网 IP）"| Bridge["🐍 feishu_bridge.py<br/>open_id 白名单 + 指令/图片路由"]
    Browser["💻 浏览器 xterm.js"] <-->|"WebSocket Binary（~0.13ms）"| GW["⚡ agentdeck-gateway（Go）<br/>原生 PTY + 鼠标追踪剥离"]
    Bridge <-->|"load-buffer / capture-pane"| TMUX["🧱 独立 systemd CGroup<br/>tmux -L agentdeck"]
    GW <-->|"attach-session"| TMUX
    TMUX --- A1["Codex CLI"]
    TMUX --- A2["Claude Code"]
    TMUX --- A3["OpenCode / AGY / Bash"]
```

---

## 飞书遥控指令一览

| 指令 | 作用 |
| --- | --- |
| 直接发文字 | 发送到当前绑定的终端 / AI Agent 会话，输出稳定后自动增量回传结果 |
| 直接发图片 | 自动下载到本地临时目录并把路径填入终端，接着发文字即可让 Agent 读图分析 |
| `/ls` | 列出当前所有持久化 `tmux` 会话、运行命令与工作目录 |
| `/new [codex\|claude\|opencode\|agy\|名称] [目录]` | 新建持久化会话并自动切过去（可选自动启动对应 AI CLI） |
| `/use <关键词>` | 切换当前遥控的目标会话 |
| `/screen [行数]` | 立即抓取当前终端最新输出（默认 40 行，最多 120 行） |
| `/esc` 或 `/key <键名...>` | 发送交互按键（如 `/esc`、`/key down enter`、`/key 2 enter`），远程跳过 TUI 确认/更新弹窗 |
| `/stop` | 向当前会话发送 `Ctrl+C` 中断执行 |
| `/kill [会话名]` | 关闭当前或指定的 `tmux` 会话 |
| `/exec <任务>` | 后台独立运行一次非交互 `codex exec` 并回传最终结果 |

---

## 快速开始（Linux / systemd）

### 1. 前置依赖
- Linux（Ubuntu / Debian 等），Go `1.22+`，Python `3.10+`，`tmux 3.x`
- 飞书遥控需要已配置好机器人身份的 [`lark-cli`](https://github.com/larksuite/cli)（开通 `im.message.receive_v1` 长连接事件）

### 2. 编译 Go PTY 网关
```bash
cd gateway
go build -o ~/.local/bin/agentdeck-gateway .
```

### 3. 安装配置与 systemd 服务
```bash
mkdir -p ~/.config/agentdeck ~/.local/share/agentdeck ~/.config/systemd/user
cp deploy/tmux.conf ~/.config/agentdeck/tmux.conf
cp bridge/feishu_bridge.py ~/.local/share/agentdeck/feishu_bridge.py
cp bridge/config.example.env ~/.config/agentdeck/bridge.env
chmod 600 ~/.config/agentdeck/bridge.env

# 编辑 ~/.config/agentdeck/bridge.env，填入你的飞书 open_id 白名单（AGENTDECK_ALLOWED_OPEN_IDS）
cp deploy/systemd/*.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agentdeck-tmux.service agentdeck-gateway.service agentdeck-feishu-bridge.service
```

### 4. 避坑小贴士（实战踩坑总结）
- **Codex 启动更新弹窗卡死**：在 `~/.codex/config.toml` 加入 `check_for_update_on_startup = false`；若已卡在任意 TUI 弹窗，飞书直接发 `/esc` 即可跳过。
- **`tmux 3.x` 目标语法**：session 级命令（`has-session` / `kill-session`）用 `-t =name`，但 pane 级命令（`capture-pane` / `paste-buffer` / `send-keys`）必须加末尾冒号 `-t =name:`。
- **安全边界**：`AGENTDECK_ALLOWED_OPEN_IDS` 未配置时桥接默认拒绝所有消息；网关默认仅监听 `127.0.0.1:8080`，建议配合反向代理 + HTTPS / Tailscale 使用。

---

## 目录结构

```text
agentdeck/
├── gateway/               # 零依赖 Go WebSocket + PTY 终端网关
│   ├── go.mod
│   └── main.go
├── bridge/                # 飞书 WebSocket 长连接 ↔ tmux/AI CLI 遥控桥接
│   ├── feishu_bridge.py
│   └── config.example.env
└── deploy/                # 独立 tmux 配置与 systemd 用户服务模板
    ├── tmux.conf
    └── systemd/
```

---

## 企业私有化定制与技术咨询

本项目开源核心协议为 **MIT**，可自由自托管与二次开发。

如果你的团队正在落地以下场景，欢迎通过 **GitHub Issue**、**知乎私信** 或邮件联系 **`dev@maxkd.com`** 交流架构与定制方案：
- **飞书 / 企微 / 钉钉私有 AI 研发与运维助手**（内网代码库/数据库/巡检/告警自动化）
- **低成本边缘基础设施与私有化部署**（Cloudflare Workers/R2 零出口费交付、免安装远程协助通道）
- **软硬件 / IoT 设备采集、云端平台与移动端全栈架构咨询**
