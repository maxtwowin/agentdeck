#!/usr/bin/env python3
"""AgentDeck Feishu/Lark <-> tmux & AI CLI remote control bridge via lark-cli WebSocket."""
import collections
import datetime
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid


HOME = pathlib.Path.home()
STATE_DIR = pathlib.Path(os.environ.get("AGENTDECK_STATE_DIR", str(HOME / ".agentdeck"))).expanduser()
STATE_DIR.mkdir(parents=True, exist_ok=True)
META_FILE = STATE_DIR / "meta.json"
STATE_FILE = STATE_DIR / "feishu-bridge-state.json"
TEMP_IMG_DIR = pathlib.Path(os.environ.get("AGENTDECK_UPLOAD_DIR", "/tmp/agentdeck-uploads"))
DEFAULT_CWD = str(pathlib.Path(os.environ.get("AGENTDECK_DEFAULT_CWD", str(HOME))).expanduser())

LARK_CLI = os.environ.get("AGENTDECK_LARK_CLI") or shutil.which("lark-cli") or "lark-cli"
TMUX_BIN = os.environ.get("AGENTDECK_TMUX_BIN") or shutil.which("tmux") or "tmux"
TMUX_SOCKET = os.environ.get("AGENTDECK_TMUX_SOCKET", "agentdeck")

CODEX_BIN = os.environ.get("AGENTDECK_CODEX_BIN") or shutil.which("codex") or "codex"
CLAUDE_BIN = os.environ.get("AGENTDECK_CLAUDE_BIN") or shutil.which("claude") or "claude"
OPENCODE_BIN = os.environ.get("AGENTDECK_OPENCODE_BIN") or shutil.which("opencode") or "opencode"
AGY_BIN = os.environ.get("AGENTDECK_AGY_BIN") or shutil.which("agy") or "agy"

PROXY_URL = os.environ.get("AGENTDECK_PROXY_URL", "").strip()
ALLOWED_OPEN_IDS = {
    x.strip()
    for x in os.environ.get("AGENTDECK_ALLOWED_OPEN_IDS", "").split(",")
    if x.strip()
}

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
IMG_KEY_RE = re.compile(r"\b(img_v[0-9]_[A-Za-z0-9_-]+|img_[A-Za-z0-9_-]{8,})\b")

STOP_EVENT = threading.Event()


def _direct_env() -> dict:
    """Force direct connection for Feishu/Lark API calls."""
    env = dict(os.environ)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    return env


def _agent_env() -> dict:
    """Environment for AI CLI subcommands (uses AGENTDECK_PROXY_URL when configured)."""
    env = dict(os.environ)
    if PROXY_URL:
        env["HTTP_PROXY"] = PROXY_URL
        env["HTTPS_PROXY"] = PROXY_URL
        env["http_proxy"] = PROXY_URL
        env["https_proxy"] = PROXY_URL
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["no_proxy"] = "127.0.0.1,localhost"
    return env


def strip_ansi(s: str) -> str:
    return ANSI_RE.sub("", s or "")


def load_titles() -> dict:
    try:
        if META_FILE.is_file():
            return dict(json.loads(META_FILE.read_text(encoding="utf-8")).get("shell_titles") or {})
    except Exception:
        pass
    return {}


def list_tmux_sessions() -> list[dict]:
    fmt = "#{session_name}\t#{pane_current_command}\t#{pane_current_path}"
    p = subprocess.run([TMUX_BIN, "-L", TMUX_SOCKET, "list-sessions", "-F", fmt], capture_output=True, text=True, timeout=5)
    if p.returncode != 0:
        return []
    titles = load_titles()
    out = []
    for ln in p.stdout.splitlines():
        parts = ln.split("\t")
        if len(parts) < 3:
            continue
        name = parts[0]
        out.append({
            "name": name,
            "title": titles.get(name) or name,
            "cmd": parts[1],
            "cwd": parts[2],
        })
    return out


def capture_tmux_pane(session: str, lines: int = 45) -> str:
    p = subprocess.run(
        [TMUX_BIN, "-L", TMUX_SOCKET, "capture-pane", "-p", "-J", "-S", f"-{max(20, lines)}", "-t", f"={session}:"],
        capture_output=True, text=True, timeout=5,
    )
    if p.returncode != 0:
        return ""
    cleaned = [ln.rstrip() for ln in strip_ansi(p.stdout).splitlines()]
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    return "\n".join(cleaned[-lines:])


def send_tmux_input(session: str, text: str, enter: bool = True) -> bool:
    env = {**os.environ, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    if text:
        buf_name = f"ad-{uuid.uuid4().hex[:8]}"
        p_load = subprocess.run(
            [TMUX_BIN, "-L", TMUX_SOCKET, "load-buffer", "-b", buf_name, "-"],
            input=text.encode("utf-8"), capture_output=True, timeout=5, env=env,
        )
        if p_load.returncode != 0:
            print(f"[bridge] load-buffer failed: {p_load.stderr.decode('utf-8', 'ignore')}", file=sys.stderr, flush=True)
            return False
        p_paste = subprocess.run(
            [TMUX_BIN, "-L", TMUX_SOCKET, "paste-buffer", "-d", "-b", buf_name, "-t", f"={session}:"],
            capture_output=True, timeout=5, env=env,
        )
        if p_paste.returncode != 0:
            print(f"[bridge] paste-buffer failed: {p_paste.stderr.decode('utf-8', 'ignore')}", file=sys.stderr, flush=True)
            return False
    if enter:
        time.sleep(0.08)
        p2 = subprocess.run([TMUX_BIN, "-L", TMUX_SOCKET, "send-keys", "-t", f"={session}:", "Enter"], capture_output=True, timeout=5, env=env)
        if p2.returncode != 0:
            print(f"[bridge] send Enter failed: {p2.stderr.decode('utf-8', 'ignore')}", file=sys.stderr, flush=True)
            return False
    return True


def create_tmux_session(cwd: str = "", name_hint: str = "", launch_cmd: str = "") -> tuple[bool, str, str]:
    target_dir = pathlib.Path(cwd or DEFAULT_CWD).expanduser()
    try:
        target_dir = target_dir.resolve()
    except Exception:
        return False, f"无效目录：{cwd}", ""
    if not target_dir.is_dir():
        return False, f"目录不存在：{target_dir}", ""

    base = re.sub(r"[^A-Za-z0-9_-]+", "-", (name_hint or target_dir.name or "shell").strip()).strip("-")[:18] or "shell"
    sname = f"{base}-{uuid.uuid4().hex[:4]}"
    p = subprocess.run([TMUX_BIN, "-L", TMUX_SOCKET, "new-session", "-d", "-s", sname, "-c", str(target_dir)], capture_output=True, text=True, timeout=6)
    if p.returncode != 0:
        return False, p.stderr.strip() or "创建 tmux 会话失败", ""
    for opt in (
        ["set-option", "-t", sname, "history-limit", "100000"],
        ["set-option", "-t", sname, "status", "off"],
        ["set-option", "-t", sname, "mouse", "on"],
    ):
        subprocess.run([TMUX_BIN, "-L", TMUX_SOCKET, *opt], capture_output=True, timeout=3)

    try:
        meta = json.loads(META_FILE.read_text(encoding="utf-8")) if META_FILE.is_file() else {}
    except Exception:
        meta = {}
    meta.setdefault("shell_titles", {})
    title = f"{name_hint or target_dir.name} (飞书)"[:48]
    meta["shell_titles"][sname] = title
    try:
        META_FILE.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

    if launch_cmd:
        time.sleep(0.3)
        send_tmux_input(sname, launch_cmd, enter=True)
    return True, title, sname


def kill_tmux_session(sname: str) -> bool:
    p = subprocess.run([TMUX_BIN, "-L", TMUX_SOCKET, "kill-session", "-t", f"={sname}"], capture_output=True, timeout=5)
    try:
        if META_FILE.is_file():
            meta = json.loads(META_FILE.read_text(encoding="utf-8"))
            (meta.get("shell_titles") or {}).pop(sname, None)
            META_FILE.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return p.returncode == 0


def send_tmux_ctrl_c(session: str) -> bool:
    p = subprocess.run([TMUX_BIN, "-L", TMUX_SOCKET, "send-keys", "-t", f"={session}:", "C-c"], capture_output=True, timeout=5)
    return p.returncode == 0


_KEY_ALIASES = {
    "esc": "Escape",
    "escape": "Escape",
    "enter": "Enter",
    "ret": "Enter",
    "return": "Enter",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "tab": "Tab",
    "btab": "BTab",
    "space": "Space",
    "bs": "BSpace",
    "backspace": "BSpace",
    "ctrl-c": "C-c",
    "c-c": "C-c",
    "ctrl-d": "C-d",
    "c-d": "C-d",
    "ctrl-l": "C-l",
    "c-l": "C-l",
}


def send_tmux_keys(session: str, tokens: list[str]) -> bool:
    for tok in tokens:
        low = tok.strip().lower()
        if not low:
            continue
        tmux_key = _KEY_ALIASES.get(low)
        if tmux_key:
            cmd = [TMUX_BIN, "-L", TMUX_SOCKET, "send-keys", "-t", f"={session}:", tmux_key]
        else:
            cmd = [TMUX_BIN, "-L", TMUX_SOCKET, "send-keys", "-t", f"={session}:", "-l", tok]
        p = subprocess.run(cmd, capture_output=True, timeout=5)
        if p.returncode != 0:
            return False
        time.sleep(0.12)
    return True


def reply_feishu(message_id: str, text: str):
    msg = (text or "").strip()
    if not msg:
        return
    if len(msg) > 3800:
        msg = msg[:3750] + "\n...(内容过长已截断)"
    cmd = [LARK_CLI, "im", "+messages-reply", "--as", "bot", "--message-id", message_id, "--text", msg]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=_direct_env())
        if p.returncode != 0:
            print(f"[bridge] reply failed: {p.stderr[:240]}", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"[bridge] reply exception: {e}", file=sys.stderr, flush=True)


def download_feishu_image(message_id: str, file_key: str) -> str:
    TEMP_IMG_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(TEMP_IMG_DIR, 0o700)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = TEMP_IMG_DIR / f"feishu-{ts}-{uuid.uuid4().hex[:6]}.png"
    cmd = [
        LARK_CLI, "im", "+messages-resources-download",
        "--as", "bot", "--message-id", message_id, "--file-key", file_key,
        "--type", "image", "--output", str(out_path),
    ]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=25, env=_direct_env())
    if p.returncode == 0 and out_path.is_file():
        os.chmod(out_path, 0o600)
        return str(out_path)
    return ""


class FeishuBridge:
    def __init__(self):
        self.lock = threading.Lock()
        self.seen_ids = collections.deque(maxlen=500)
        self.target_session = self._load_target()

    def _load_target(self) -> str:
        try:
            if STATE_FILE.is_file():
                d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if d.get("target_session"):
                    return str(d["target_session"])
        except Exception:
            pass
        return ""

    def _save_target(self, name: str):
        self.target_session = name
        try:
            STATE_FILE.write_text(json.dumps({"target_session": name}, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def resolve_target(self) -> dict | None:
        sessions = list_tmux_sessions()
        if not sessions:
            return None
        if self.target_session:
            for s in sessions:
                if s["name"] == self.target_session:
                    return s
        for s in sessions:
            if any(k in (s["name"] + s["title"] + s["cmd"]).lower() for k in ("codex", "claude", "opencode")):
                self._save_target(s["name"])
                return s
        self._save_target(sessions[0]["name"])
        return sessions[0]

    def _watch_and_report(self, session: str, label: str, message_id: str, before_snap: str):
        """Wait for tmux pane output to change and settle, then send the latest delta back to Feishu."""
        t0 = time.monotonic()
        last_snap = before_snap
        last_change = t0
        changed = False
        max_wait = 180.0
        settle_sec = 8.0

        while not STOP_EVENT.is_set() and (time.monotonic() - t0) < max_wait:
            time.sleep(2.0)
            cur = capture_tmux_pane(session, lines=60)
            if cur != last_snap:
                last_snap = cur
                last_change = time.monotonic()
                changed = True
            elif changed and (time.monotonic() - last_change) >= settle_sec:
                break

        if not changed:
            return
        before_lines = before_snap.splitlines()
        after_lines = last_snap.splitlines()
        diff_start = 0
        for i in range(min(len(before_lines), len(after_lines))):
            if before_lines[i] != after_lines[i]:
                diff_start = i
                break
        else:
            diff_start = min(len(before_lines), len(after_lines))
        tail = "\n".join(after_lines[max(0, diff_start - 2):])[-3200:].strip()
        if not tail:
            tail = "\n".join(after_lines[-35:])[-3200:].strip()
        reply_feishu(message_id, f"📺 [{label}] 最新输出：\n\n{tail}")

    def _run_codex_exec(self, prompt: str, cwd: str, message_id: str):
        reply_feishu(message_id, f"⚙️ 已启动独立 codex exec（目录：{cwd}），执行完成后自动回复...")
        try:
            p = subprocess.run(
                [CODEX_BIN, "exec", "-C", cwd, "--skip-git-repo-check", prompt],
                capture_output=True, text=True, timeout=600, env=_agent_env(),
            )
            out = (p.stdout or "").strip() or (p.stderr or "").strip() or "(无输出)"
            reply_feishu(message_id, f"✅ codex exec 完成（exit={p.returncode}）：\n\n{out[-3400:]}")
        except subprocess.TimeoutExpired:
            reply_feishu(message_id, "⏱️ codex exec 执行超过 10 分钟超时，已中止。")
        except Exception as e:
            reply_feishu(message_id, f"❌ codex exec 执行失败：{e}")

    def handle_event(self, ev: dict):
        msg_id = str(ev.get("message_id") or ev.get("id") or "")
        if not msg_id:
            return
        with self.lock:
            if msg_id in self.seen_ids:
                return
            self.seen_ids.append(msg_id)

        sender = ev.get("sender") or {}
        if sender.get("sender_type") == "app":
            return
        open_id = str(sender.get("id") or sender.get("open_id") or "")
        if not ALLOWED_OPEN_IDS:
            print("[bridge] WARNING: AGENTDECK_ALLOWED_OPEN_IDS is empty; rejecting all messages for safety.", file=sys.stderr, flush=True)
            return
        if open_id not in ALLOWED_OPEN_IDS:
            print(f"[bridge] ignored unauthorized sender={open_id}", flush=True)
            return

        mtype = str(ev.get("message_type") or "text")
        raw_content = str(ev.get("content") or "").strip()
        text = re.sub(r"@_user_\d+\s*", "", raw_content)
        for m in (ev.get("mentions") or []):
            if isinstance(m, dict):
                mname = str(m.get("name") or "").strip()
                mkey = str(m.get("key") or "").strip()
                if mkey:
                    text = text.replace(mkey, "")
                if mname:
                    text = re.sub(r"@" + re.escape(mname) + r"\s*", "", text)
        text = text.strip()
        print(f"[bridge] recv msg_id={msg_id} type={mtype} text={text[:80]!r}", flush=True)

        if mtype == "image":
            m = IMG_KEY_RE.search(raw_content)
            if not m:
                reply_feishu(msg_id, "未解析到图片 key，无法下载。")
                return
            img_path = download_feishu_image(msg_id, m.group(1))
            if not img_path:
                reply_feishu(msg_id, "图片下载失败。")
                return
            tgt = self.resolve_target()
            if not tgt:
                reply_feishu(msg_id, f"🖼️ 图片已保存到 {img_path}（当前无活跃终端会话）。")
                return
            send_tmux_input(tgt["name"], img_path + " ", enter=False)
            reply_feishu(msg_id, f"🖼️ 图片已保存到 {img_path} 并填入 [{tgt['title']}]，直接发文字即可让 Agent 分析。")
            return

        if not text:
            return

        if text in ("/help", "帮助", "?"):
            reply_feishu(msg_id, (
                "🤖 AgentDeck 飞书遥控指令：\n"
                "• 直接发文字：发送到当前绑定的 Shell/Agent 会话，输出稳定后自动回传结果\n"
                "• 直接发图片：保存到临时目录并自动填入终端路径\n"
                "• /ls：查看所有 tmux 会话\n"
                "• /new [codex|claude|opencode|agy|名称] [目录]：新建持久化 Shell 并自动切过去\n"
                "• /use <关键词>：切换目标会话\n"
                "• /screen [行数]：截取当前终端最新输出\n"
                "• /key <键名...>：发送交互按键（如 /key esc、/key down enter，支持 /esc 快捷跳过弹窗）\n"
                "• /stop：发送 Ctrl+C 中断当前任务\n"
                "• /kill [会话名]：关闭当前或指定会话\n"
                "• /exec <任务>：后台独立执行一次 codex exec 并回传最终结果"
            ))
            return

        if text == "/ls":
            sessions = list_tmux_sessions()
            cur = self.resolve_target()
            cur_name = cur["name"] if cur else ""
            if not sessions:
                reply_feishu(msg_id, "当前没有活跃的 tmux 会话，发送 /new codex 创建一个。")
                return
            lines = ["📋 当前 AgentDeck Shell 会话："]
            for s in sessions:
                mark = "👉 " if s["name"] == cur_name else "   "
                lines.append(f"{mark}{s['title']} ({s['name']}) · [{s['cmd']}] · {s['cwd']}")
            reply_feishu(msg_id, "\n".join(lines))
            return

        if text == "/new" or text.startswith("/new "):
            parts = text.split()[1:]
            cwd = DEFAULT_CWD
            tool_or_name = ""
            for p in parts:
                if p.startswith("/") or p.startswith("~"):
                    cwd = p
                elif not tool_or_name:
                    tool_or_name = p
            low = tool_or_name.lower()
            launch_map = {
                "codex": CODEX_BIN,
                "claude": CLAUDE_BIN,
                "opencode": OPENCODE_BIN,
                "agy": AGY_BIN,
            }
            launch_cmd = launch_map.get(low, "")
            ok, title_or_err, sname = create_tmux_session(cwd=cwd, name_hint=tool_or_name or "shell", launch_cmd=launch_cmd)
            if not ok:
                reply_feishu(msg_id, f"❌ 创建失败：{title_or_err}")
                return
            self._save_target(sname)
            extra = f"，并已自动启动 {low}" if launch_cmd else ""
            reply_feishu(msg_id, f"✅ 已新建持久化 Shell：{title_or_err} ({sname})\n目录：{pathlib.Path(cwd).expanduser()}\n已设为当前遥控目标{extra}。")
            return

        if text == "/kill" or text.startswith("/kill "):
            kw = text[5:].strip().lower()
            if kw:
                sessions = list_tmux_sessions()
                tgt = next((s for s in sessions if kw in s["name"].lower() or kw in s["title"].lower()), None)
            else:
                tgt = self.resolve_target()
            if not tgt:
                reply_feishu(msg_id, "未找到要关闭的会话。")
                return
            kill_tmux_session(tgt["name"])
            if self.target_session == tgt["name"]:
                self._save_target("")
            reply_feishu(msg_id, f"🗑️ 已关闭会话：{tgt['title']} ({tgt['name']})")
            return

        if text.startswith("/use "):
            kw = text[5:].strip().lower()
            sessions = list_tmux_sessions()
            matched = next((s for s in sessions if kw in s["name"].lower() or kw in s["title"].lower() or kw in s["cmd"].lower()), None)
            if not matched:
                reply_feishu(msg_id, f"未找到匹配「{kw}」的会话，发送 /ls 查看可用会话。")
                return
            self._save_target(matched["name"])
            reply_feishu(msg_id, f"✅ 已切换遥控目标为：{matched['title']} ({matched['name']} · {matched['cmd']})")
            return

        if text.startswith("/screen"):
            parts = text.split()
            n_lines = 40
            if len(parts) > 1 and parts[1].isdigit():
                n_lines = max(10, min(120, int(parts[1])))
            tgt = self.resolve_target()
            if not tgt:
                reply_feishu(msg_id, "当前没有活跃的 tmux 会话。")
                return
            snap = capture_tmux_pane(tgt["name"], lines=n_lines)
            reply_feishu(msg_id, f"📺 [{tgt['title']}] 最新 {n_lines} 行：\n\n{snap or '(空白)'}")
            return

        if text == "/esc" or text.startswith("/key "):
            tokens = ["esc"] if text == "/esc" else text.split()[1:]
            tgt = self.resolve_target()
            if not tgt:
                reply_feishu(msg_id, "当前没有活跃会话。")
                return
            if not tokens:
                reply_feishu(msg_id, "用法：/key esc 或 /key down enter 或 /key 2 enter")
                return
            if not send_tmux_keys(tgt["name"], tokens):
                reply_feishu(msg_id, f"❌ 向 [{tgt['title']}] 发送按键失败。")
                return
            time.sleep(0.5)
            snap = capture_tmux_pane(tgt["name"], lines=25)
            reply_feishu(msg_id, f"⌨️ 已向 [{tgt['title']}] 发送按键：{' '.join(tokens)}\n\n{snap or '(空白)'}")
            return

        if text == "/stop":
            tgt = self.resolve_target()
            if not tgt:
                reply_feishu(msg_id, "当前没有活跃会话。")
                return
            send_tmux_ctrl_c(tgt["name"])
            reply_feishu(msg_id, f"⏹ 已向 [{tgt['title']}] 发送 Ctrl+C。")
            return

        if text.startswith("/exec "):
            prompt = text[6:].strip()
            if not prompt:
                reply_feishu(msg_id, "用法：/exec <要让 Codex 执行的任务>")
                return
            tgt = self.resolve_target()
            cwd = tgt["cwd"] if tgt and pathlib.Path(tgt["cwd"]).is_dir() else DEFAULT_CWD
            threading.Thread(target=self._run_codex_exec, args=(prompt, cwd, msg_id), daemon=True).start()
            return

        tgt = self.resolve_target()
        if not tgt:
            reply_feishu(msg_id, "当前没有活跃会话，请先发送 /new codex 创建，或使用 /exec <任务>。")
            return
        before_snap = capture_tmux_pane(tgt["name"], lines=60)
        ok = send_tmux_input(tgt["name"], text, enter=True)
        if not ok:
            reply_feishu(msg_id, f"❌ 向 [{tgt['title']}] 发送指令失败。")
            return
        reply_feishu(msg_id, f"📨 已发送至 [{tgt['title']}]（{tgt['cmd']}），输出稳定后将自动回传...")
        threading.Thread(target=self._watch_and_report, args=(tgt["name"], tgt["title"], msg_id, before_snap), daemon=True).start()

    def run_forever(self):
        while not STOP_EVENT.is_set():
            cmd = [LARK_CLI, "event", "consume", "im.message.receive_v1", "--as", "bot"]
            print("[bridge] starting lark-cli event consumer...", flush=True)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=_direct_env(),
            )

            def _drain_stderr(p):
                assert p.stderr is not None
                for ln in p.stderr:
                    print("[lark-event]", ln.rstrip(), flush=True)

            t_err = threading.Thread(target=_drain_stderr, args=(proc,), daemon=True)
            t_err.start()

            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if STOP_EVENT.is_set():
                        break
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        ev = json.loads(s)
                        if isinstance(ev, dict):
                            threading.Thread(target=self.handle_event, args=(ev,), daemon=True).start()
                    except json.JSONDecodeError:
                        pass
            finally:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if not STOP_EVENT.is_set():
                print("[bridge] consumer exited; restarting in 3s...", flush=True)
                time.sleep(3)


def main():
    def _on_sig(signum, frame):
        STOP_EVENT.set()
    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)
    FeishuBridge().run_forever()


if __name__ == "__main__":
    main()
