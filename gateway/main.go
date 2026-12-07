package main

import (
	"bufio"
	"bytes"
	"crypto/hmac"
	"crypto/sha1"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"
)

const (
	tiocgptn   = 0x80045430
	tiocsptlck = 0x40045431
	tiocswinsz = 0x5413
)

var (
	sessionRe    = regexp.MustCompile(`^[A-Za-z0-9_-]{1,48}$`)
	mouseTrackRe = regexp.MustCompile(`\x1b\[\?((?:[0-9]+;)*)(1000|1002|1003|1005|1006|1015)((?:;[0-9]+)*)h`)
)

type winsize struct {
	Row    uint16
	Col    uint16
	Xpixel uint16
	Ypixel uint16
}

type authConfig struct {
	CookieSecret string `json:"cookie_secret"`
}

func loadCookieSecret(authFile string) (string, error) {
	b, err := os.ReadFile(authFile)
	if err != nil {
		return "", err
	}
	var cfg authConfig
	if err := json.Unmarshal(b, &cfg); err != nil {
		return "", err
	}
	if cfg.CookieSecret == "" {
		return "", errors.New("empty cookie_secret")
	}
	return cfg.CookieSecret, nil
}

func (g *shellGateway) authorize(r *http.Request) (int64, bool) {
	// Optional Bearer / query token auth for standalone usage
	if g.token != "" {
		hdr := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
		tok := strings.TrimSpace(hdr)
		if tok == "" {
			tok = strings.TrimSpace(r.URL.Query().Get("token"))
		}
		if hmac.Equal([]byte(tok), []byte(g.token)) {
			return time.Now().Add(24 * time.Hour).Unix(), true
		}
		return 0, false
	}
	// If no authFile and no token are configured, allow local-only usage
	if g.authFile == "" {
		return time.Now().Add(24 * time.Hour).Unix(), true
	}
	c, err := r.Cookie(g.cookieName)
	if err != nil || c.Value == "" {
		return 0, false
	}
	parts := strings.Split(c.Value, ".")
	if len(parts) != 3 {
		return 0, false
	}
	exp, err := strconv.ParseInt(parts[0], 10, 64)
	if err != nil || exp <= time.Now().Unix() {
		return 0, false
	}
	secret, err := loadCookieSecret(g.authFile)
	if err != nil {
		return 0, false
	}
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte(parts[0] + "." + parts[1]))
	expected := hex.EncodeToString(mac.Sum(nil))
	if !hmac.Equal([]byte(expected), []byte(parts[2])) {
		return 0, false
	}
	return exp, true
}

// stripMouseTracking prevents TUI apps (like Codex / Claude Code) from hijacking
// browser mouse selection & scrollback inside xterm.js.
func stripMouseTracking(data []byte) []byte {
	if !bytes.Contains(data, []byte("\x1b[?")) {
		return data
	}
	cur := data
	for {
		next := mouseTrackRe.ReplaceAllFunc(cur, func(m []byte) []byte {
			sub := mouseTrackRe.FindSubmatch(m)
			if len(sub) < 4 {
				return nil
			}
			pre := sub[1]
			post := bytes.TrimPrefix(sub[3], []byte(";"))
			if len(pre) == 0 && len(post) == 0 {
				return nil
			}
			out := make([]byte, 0, len(pre)+len(post)+4)
			out = append(out, '\x1b', '[', '?')
			out = append(out, pre...)
			out = append(out, post...)
			out = bytes.TrimSuffix(out, []byte(";"))
			out = append(out, 'h')
			return out
		})
		if bytes.Equal(next, cur) {
			return next
		}
		cur = next
	}
}

func openPTY(rows, cols int) (*os.File, *os.File, error) {
	ptmx, err := os.OpenFile("/dev/ptmx", os.O_RDWR, 0)
	if err != nil {
		return nil, nil, err
	}
	var unlock int32 = 0
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, ptmx.Fd(), tiocsptlck, uintptr(unsafe.Pointer(&unlock))); errno != 0 {
		_ = ptmx.Close()
		return nil, nil, errno
	}
	var ptn uint32
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, ptmx.Fd(), tiocgptn, uintptr(unsafe.Pointer(&ptn))); errno != 0 {
		_ = ptmx.Close()
		return nil, nil, errno
	}
	slavePath := fmt.Sprintf("/dev/pts/%d", ptn)
	pts, err := os.OpenFile(slavePath, os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		_ = ptmx.Close()
		return nil, nil, err
	}
	setPTYSize(ptmx, rows, cols)
	return ptmx, pts, nil
}

func setPTYSize(ptmx *os.File, rows, cols int) {
	if rows < 5 {
		rows = 5
	} else if rows > 200 {
		rows = 200
	}
	if cols < 20 {
		cols = 20
	} else if cols > 400 {
		cols = 400
	}
	ws := winsize{Row: uint16(rows), Col: uint16(cols)}
	_, _, _ = syscall.Syscall(syscall.SYS_IOCTL, ptmx.Fd(), tiocswinsz, uintptr(unsafe.Pointer(&ws)))
}

// Minimal zero-dependency RFC 6455 WebSocket connection with mutex-protected writes.
type wsConn struct {
	conn net.Conn
	br   *bufio.Reader
	wmu  sync.Mutex
}

func upgradeWebSocket(w http.ResponseWriter, r *http.Request) (*wsConn, error) {
	if !strings.EqualFold(r.Header.Get("Upgrade"), "websocket") {
		http.Error(w, "upgrade required", http.StatusUpgradeRequired)
		return nil, errors.New("not websocket")
	}
	key := strings.TrimSpace(r.Header.Get("Sec-WebSocket-Key"))
	if key == "" {
		http.Error(w, "bad websocket key", http.StatusBadRequest)
		return nil, errors.New("missing key")
	}
	hj, ok := w.(http.Hijacker)
	if !ok {
		http.Error(w, "hijack unsupported", http.StatusInternalServerError)
		return nil, errors.New("no hijacker")
	}
	conn, rw, err := hj.Hijack()
	if err != nil {
		return nil, err
	}
	if tc, ok := conn.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
		_ = tc.SetKeepAlive(true)
		_ = tc.SetKeepAlivePeriod(20 * time.Second)
	}
	sum := sha1.Sum([]byte(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"))
	accept := base64.StdEncoding.EncodeToString(sum[:])
	resp := "HTTP/1.1 101 Switching Protocols\r\n" +
		"Upgrade: websocket\r\n" +
		"Connection: Upgrade\r\n" +
		"Sec-WebSocket-Accept: " + accept + "\r\n\r\n"
	if _, err := conn.Write([]byte(resp)); err != nil {
		_ = conn.Close()
		return nil, err
	}
	return &wsConn{conn: conn, br: rw.Reader}, nil
}

func (wc *wsConn) WriteFrame(opcode byte, payload []byte) error {
	wc.wmu.Lock()
	defer wc.wmu.Unlock()
	n := len(payload)
	var hdr [10]byte
	hdr[0] = 0x80 | (opcode & 0x0f)
	hLen := 2
	switch {
	case n < 126:
		hdr[1] = byte(n)
	case n <= 65535:
		hdr[1] = 126
		binary.BigEndian.PutUint16(hdr[2:4], uint16(n))
		hLen = 4
	default:
		hdr[1] = 127
		binary.BigEndian.PutUint64(hdr[2:10], uint64(n))
		hLen = 10
	}
	if _, err := wc.conn.Write(hdr[:hLen]); err != nil {
		return err
	}
	if n > 0 {
		if _, err := wc.conn.Write(payload); err != nil {
			return err
		}
	}
	return nil
}

func (wc *wsConn) ReadMessage() (byte, []byte, error) {
	var msgOp byte
	var out []byte
	for {
		var h [2]byte
		if _, err := io.ReadFull(wc.br, h[:]); err != nil {
			return 0, nil, err
		}
		fin := (h[0] & 0x80) != 0
		op := h[0] & 0x0f
		masked := (h[1] & 0x80) != 0
		plen := uint64(h[1] & 0x7f)
		if plen == 126 {
			var b [2]byte
			if _, err := io.ReadFull(wc.br, b[:]); err != nil {
				return 0, nil, err
			}
			plen = uint64(binary.BigEndian.Uint16(b[:]))
		} else if plen == 127 {
			var b [8]byte
			if _, err := io.ReadFull(wc.br, b[:]); err != nil {
				return 0, nil, err
			}
			plen = binary.BigEndian.Uint64(b[:])
		}
		if plen > 512*1024 {
			return 0, nil, errors.New("frame too large")
		}
		var mask [4]byte
		if masked {
			if _, err := io.ReadFull(wc.br, mask[:]); err != nil {
				return 0, nil, err
			}
		}
		buf := make([]byte, plen)
		if plen > 0 {
			if _, err := io.ReadFull(wc.br, buf); err != nil {
				return 0, nil, err
			}
			if masked {
				for i := range buf {
					buf[i] ^= mask[i&3]
				}
			}
		}
		if op == 0x8 {
			return op, buf, io.EOF
		}
		if op == 0x9 {
			_ = wc.WriteFrame(0xA, buf)
			continue
		}
		if op == 0xA {
			continue
		}
		if op != 0x0 {
			msgOp = op
		}
		out = append(out, buf...)
		if len(out) > 1024*1024 {
			return 0, nil, errors.New("message too large")
		}
		if fin {
			return msgOp, out, nil
		}
	}
}

func (wc *wsConn) Close() {
	_ = wc.conn.Close()
}

type shellGateway struct {
	tmuxBin    string
	tmuxSocket string
	authFile   string
	cookieName string
	token      string
}

func (g *shellGateway) hasSession(name string) bool {
	cmd := exec.Command(g.tmuxBin, "-L", g.tmuxSocket, "has-session", "-t", "="+name)
	return cmd.Run() == nil
}

func (g *shellGateway) captureScrollback(name string) []byte {
	cmd := exec.Command(g.tmuxBin, "-L", g.tmuxSocket, "capture-pane", "-p", "-e", "-J", "-S", "-4000", "-t", "="+name+":")
	out, err := cmd.Output()
	if err != nil || len(out) == 0 {
		return nil
	}
	return bytes.ReplaceAll(out, []byte("\n"), []byte("\r\n"))
}

func (g *shellGateway) handleListSessions(w http.ResponseWriter, r *http.Request) {
	if _, ok := g.authorize(r); !ok {
		http.Error(w, "unauthorized", http.StatusUnauthorized)
		return
	}
	cmd := exec.Command(g.tmuxBin, "-L", g.tmuxSocket, "list-sessions", "-F", "#{session_name}\t#{pane_current_command}\t#{pane_current_path}")
	out, _ := cmd.Output()
	type sess struct {
		Name string `json:"name"`
		Cmd  string `json:"cmd"`
		Cwd  string `json:"cwd"`
	}
	list := make([]sess, 0)
	for _, ln := range strings.Split(strings.TrimSpace(string(out)), "\n") {
		if ln == "" {
			continue
		}
		parts := strings.Split(ln, "\t")
		if len(parts) >= 3 {
			list = append(list, sess{Name: parts[0], Cmd: parts[1], Cwd: parts[2]})
		}
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "sessions": list})
}

func (g *shellGateway) handleShellWS(w http.ResponseWriter, r *http.Request) {
	exp, ok := g.authorize(r)
	if !ok {
		http.Error(w, "unauthorized", http.StatusUnauthorized)
		return
	}
	q := r.URL.Query()
	session := q.Get("session")
	if !sessionRe.MatchString(session) || !g.hasSession(session) {
		http.Error(w, "session not found", http.StatusNotFound)
		return
	}
	rows, _ := strconv.Atoi(q.Get("rows"))
	cols, _ := strconv.Atoi(q.Get("cols"))
	if rows <= 0 {
		rows = 34
	}
	if cols <= 0 {
		cols = 120
	}

	ws, err := upgradeWebSocket(w, r)
	if err != nil {
		return
	}
	defer ws.Close()

	ptmx, pts, err := openPTY(rows, cols)
	if err != nil {
		_ = ws.WriteFrame(0x8, nil)
		return
	}
	defer ptmx.Close()

	cmd := exec.Command(g.tmuxBin, "-L", g.tmuxSocket, "attach-session", "-t", "="+session)
	cmd.Env = append(os.Environ(), "TERM=xterm-256color", "COLORTERM=truecolor", "LANG=C.UTF-8")
	cmd.Stdin = pts
	cmd.Stdout = pts
	cmd.Stderr = pts
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true, Setctty: true, Ctty: 0}
	if err := cmd.Start(); err != nil {
		_ = pts.Close()
		_ = ws.WriteFrame(0x8, nil)
		return
	}
	_ = pts.Close()
	defer func() {
		if cmd.Process != nil {
			_ = cmd.Process.Kill()
		}
		_ = cmd.Wait()
	}()

	if hist := g.captureScrollback(session); len(hist) > 0 {
		if err := ws.WriteFrame(0x2, hist); err != nil {
			return
		}
	}

	done := make(chan struct{})
	var once sync.Once
	stop := func() {
		once.Do(func() {
			close(done)
			_ = ptmx.Close()
			ws.Close()
		})
	}

	go func() {
		tk := time.NewTicker(20 * time.Second)
		defer tk.Stop()
		for {
			select {
			case <-done:
				return
			case <-tk.C:
				if time.Now().Unix() >= exp {
					_ = ws.WriteFrame(0x8, nil)
					stop()
					return
				}
				if err := ws.WriteFrame(0x9, nil); err != nil {
					stop()
					return
				}
			}
		}
	}()

	go func() {
		defer stop()
		buf := make([]byte, 64*1024)
		for {
			n, rerr := ptmx.Read(buf)
			if n > 0 {
				out := stripMouseTracking(buf[:n])
				if len(out) > 0 {
					if werr := ws.WriteFrame(0x2, out); werr != nil {
						return
					}
				}
			}
			if rerr != nil {
				return
			}
		}
	}()

	for {
		op, payload, rerr := ws.ReadMessage()
		if rerr != nil {
			stop()
			return
		}
		if time.Now().Unix() >= exp {
			_ = ws.WriteFrame(0x8, nil)
			stop()
			return
		}
		if op == 0x2 {
			if len(payload) > 0 {
				if _, werr := ptmx.Write(payload); werr != nil {
					stop()
					return
				}
			}
		} else if op == 0x1 {
			var sz struct {
				Rows int `json:"rows"`
				Cols int `json:"cols"`
			}
			if json.Unmarshal(payload, &sz) == nil && sz.Rows > 0 && sz.Cols > 0 {
				setPTYSize(ptmx, sz.Rows, sz.Cols)
			}
		}
	}
}

func main() {
	listenAddr := flag.String("listen", "127.0.0.1:8080", "gateway listen address")
	backendURL := flag.String("backend", "", "optional upstream HTTP backend URL for reverse proxy")
	authFile := flag.String("auth", "", "optional JSON auth file containing cookie_secret")
	cookieName := flag.String("cookie-name", "agentdeck_session", "session cookie name when -auth is set")
	token := flag.String("token", os.Getenv("AGENTDECK_TOKEN"), "optional Bearer/query token for standalone auth")
	tmuxSocket := flag.String("tmux-socket", "agentdeck", "tmux server socket name")
	tmuxBinFlag := flag.String("tmux-bin", "", "optional explicit path to tmux binary")
	flag.Parse()

	tmuxBin := strings.TrimSpace(*tmuxBinFlag)
	if tmuxBin == "" {
		if p, err := exec.LookPath("tmux"); err == nil {
			tmuxBin = p
		} else {
			tmuxBin = "tmux"
		}
	}

	cleanedAuth := ""
	if strings.TrimSpace(*authFile) != "" {
		cleanedAuth = filepath.Clean(*authFile)
	}

	gw := &shellGateway{
		tmuxBin:    tmuxBin,
		tmuxSocket: *tmuxSocket,
		authFile:   cleanedAuth,
		cookieName: *cookieName,
		token:      strings.TrimSpace(*token),
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true,"service":"agentdeck-gateway"}`))
	})
	mux.HandleFunc("/api/sessions", gw.handleListSessions)
	mux.HandleFunc("/api/shell/ws", gw.handleShellWS)

	if strings.TrimSpace(*backendURL) != "" {
		target, err := url.Parse(*backendURL)
		if err != nil {
			log.Fatalf("invalid backend url: %v", err)
		}
		proxy := httputil.NewSingleHostReverseProxy(target)
		proxy.FlushInterval = -1
		proxy.Transport = &http.Transport{
			Proxy: nil,
			DialContext: (&net.Dialer{
				Timeout:   10 * time.Second,
				KeepAlive: 30 * time.Second,
			}).DialContext,
			MaxIdleConns:          128,
			MaxIdleConnsPerHost:   64,
			IdleConnTimeout:       90 * time.Second,
			ResponseHeaderTimeout: 120 * time.Second,
		}
		origDirector := proxy.Director
		proxy.Director = func(req *http.Request) {
			origHost := req.Host
			origDirector(req)
			req.Host = origHost
		}
		mux.Handle("/", proxy)
	}

	srv := &http.Server{
		Addr:    *listenAddr,
		Handler: mux,
	}
	log.Printf("agentdeck-gateway listening on %s (tmux=%s socket=%s)", *listenAddr, tmuxBin, *tmuxSocket)
	log.Fatal(srv.ListenAndServe())
}
