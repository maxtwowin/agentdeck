# AgentDeck

**Self-hosted AI coding & ops deck: zero-dependency Go Web PTY gateway (~0.13ms echo) + persistent `tmux` in an independent systemd cgroup + Feishu/Lark WebSocket remote control (zero public IP required).**

[中文 README](./README.md)

---

## Highlights

- **Zero-Dependency Go PTY Gateway (`gateway/`)**: Pure Go stdlib RFC 6455 WebSocket + Linux `/dev/ptmx` PTY bridge with ~0.13ms local echo latency. Strips TUI mouse-tracking escape sequences (`1000/1002/1003/1006`) so browser scrollback and text selection keep working smoothly inside `xterm.js`.
- **Crash-Proof `tmux` Sessions**: Runs `tmux` in its own `systemd --user` cgroup (`agentdeck-tmux.service`) so restarting the gateway or bridge never kills active Codex / Claude Code / OpenCode sessions.
- **Chat-Driven Remote Control (`bridge/`)**: Connects to Feishu/Lark via outbound WebSocket (`lark-cli event consume`) — no public IP or webhook domain needed. Enforces strict `open_id` allowlisting, UTF-8 safe `load-buffer`/`paste-buffer` input, image upload passthrough, and `/key` / `/esc` controls for TUI prompts.

## Quick Start

```bash
# 1. Build the Go PTY gateway
cd gateway && go build -o ~/.local/bin/agentdeck-gateway .

# 2. Configure Feishu bridge & systemd units
mkdir -p ~/.config/agentdeck ~/.local/share/agentdeck ~/.config/systemd/user
cp deploy/tmux.conf ~/.config/agentdeck/tmux.conf
cp bridge/feishu_bridge.py ~/.local/share/agentdeck/feishu_bridge.py
cp bridge/config.example.env ~/.config/agentdeck/bridge.env
chmod 600 ~/.config/agentdeck/bridge.env
# Edit ~/.config/agentdeck/bridge.env and set AGENTDECK_ALLOWED_OPEN_IDS

cp deploy/systemd/*.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agentdeck-tmux.service agentdeck-gateway.service agentdeck-feishu-bridge.service
```

## Consulting & Custom Deployment

Need a private AI coding/ops workflow (Feishu/Lark/Slack/Telegram bridges), low-cost Cloudflare Workers/R2 edge infrastructure, or full-stack IoT/device telemetry architecture for your team?

Reach out via email: **dev@maxkd.com**

## License

MIT
