package main

import (
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	pty "github.com/aymanbagabas/go-pty"
	uv "github.com/charmbracelet/ultraviolet"
	"github.com/charmbracelet/x/vt"
)

const (
	// frameDelay coalesces bursts of PTY output into one frame.
	frameDelay = 8 * time.Millisecond
	// frameInterval caps the frame rate under sustained output.
	frameInterval = 16 * time.Millisecond

	// floodLines history lines in one frame mean the program is flooding;
	// frames are then spaced floodInterval apart.
	floodLines    = 500
	floodInterval = 80 * time.Millisecond

	defaultScrollback = 10000
)

type session struct {
	id   string
	out  *emitter
	pty  pty.Pty
	cmd  *pty.Cmd
	done func(code int)

	// Set (under the server's lock) when the program ended while no plugin
	// was attached: the session is kept so a reconnecting plugin can see it.
	exited   bool
	exitCode int

	mu   sync.Mutex // guards em, cols, rows, sent, histTotal, histEpoch
	em   *vt.Emulator
	cols int
	rows int
	// How much of the emulator's scrollback the plugin has been sent: the
	// plugin keeps its own copy of the history so Sublime can scroll it.
	histTotal uint64
	histEpoch uint64
	sent      []row // rows as last sent to the plugin (nil entry = unknown)
	sentOK    []bool
	// Where the last mouse click landed, so wheel events (which the plugin
	// sends without a position) go to the same place. -1 = never clicked.
	mouseX, mouseY int
	// Inline images (OSC 1337) seen since the last frame, and a counter for
	// their ids.
	images    []pendingImage
	nextImage int
	multipart *multipartImage // an image arriving in pieces

	dirty    chan struct{}
	closed   chan struct{}
	killOnce sync.Once
}

func newSession(req request, out *emitter, done func(code int)) (*session, error) {
	cols, rows := req.Cols, req.Rows
	if cols < 2 {
		cols = 80
	}
	if rows < 1 {
		rows = 24
	}

	path, err := exec.LookPath(req.Cmd[0])
	if err != nil {
		return nil, err
	}
	p, err := pty.New()
	if err != nil {
		return nil, err
	}
	if err := p.Resize(cols, rows); err != nil {
		p.Close()
		return nil, err
	}

	cmd := p.Command(path, req.Cmd[1:]...)
	cmd.Dir = req.Cwd
	if cmd.Dir != "" {
		if st, err := os.Stat(cmd.Dir); err != nil || !st.IsDir() {
			cmd.Dir = ""
		}
	}
	cmd.Env = buildEnv(req.Env)
	if err := cmd.Start(); err != nil {
		p.Close()
		return nil, err
	}

	s := &session{
		id:     req.ID,
		out:    out,
		pty:    p,
		cmd:    cmd,
		done:   done,
		em:     vt.NewEmulator(cols, rows),
		cols:   cols,
		rows:   rows,
		dirty:  make(chan struct{}, 1),
		closed: make(chan struct{}),
		mouseX: -1,
		mouseY: -1,
	}
	sb := req.Scrollback
	if sb <= 0 {
		sb = defaultScrollback
	}
	s.em.SetScrollbackSize(sb)
	s.resetSent()
	s.em.SetCallbacks(vt.Callbacks{
		Title: func(t string) {
			out.emit(map[string]any{"ev": "title", "id": s.id, "title": t})
		},
		Bell: func() {
			out.emit(map[string]any{"ev": "bell", "id": s.id})
		},
		WorkingDirectory: func(dir string) {
			out.emit(map[string]any{"ev": "cwd", "id": s.id, "cwd": dir})
		},
	})
	// Desktop notifications from programs (agent CLIs use these to say a
	// turn is done or input is needed): OSC 9 and OSC 777 ;notify.
	for _, cmd := range []int{9, 777} {
		s.em.RegisterOscHandler(cmd, func(data []byte) bool {
			if title, body, ok := parseNotify(data); ok {
				out.emit(map[string]any{"ev": "notify", "id": s.id, "title": title, "body": body})
			}
			return true
		})
	}

	s.em.RegisterOscHandler(1337, func(data []byte) bool {
		if img, ok := imageCommand(&s.multipart, data); ok {
			s.nextImage++
			sb := s.em.Scrollback()
			line := int(sb.Total()-s.histTotal) + s.em.CursorPosition().Y
			s.images = append(s.images, pendingImage{id: s.nextImage, line: line})
			out.emit(map[string]any{
				"ev": "image", "id": s.id, "iid": s.nextImage,
				"data": img.data, "w": img.width, "h": img.height, "args": img.args,
			})
		}
		return true
	})

	go s.readLoop()
	go s.replyLoop()
	go s.frameLoop()
	go s.waitLoop()
	return s, nil
}

func buildEnv(extra map[string]string) []string {
	env := map[string]string{}
	for _, kv := range os.Environ() {
		if i := strings.IndexByte(kv, '='); i > 0 {
			env[kv[:i]] = kv[i+1:]
		}
	}
	env["TERM"] = "xterm-256color"
	env["COLORTERM"] = "truecolor"
	env["TERM_PROGRAM"] = "TermDock"
	env["TERM_PROGRAM_VERSION"] = version
	for k, v := range extra {
		env[k] = v
	}
	out := make([]string, 0, len(env))
	for k, v := range env {
		out = append(out, k+"="+v)
	}
	return out
}

// readLoop feeds PTY output into the emulator.
func (s *session) readLoop() {
	buf := make([]byte, 64*1024)
	for {
		n, err := s.pty.Read(buf)
		if n > 0 {
			s.mu.Lock()
			s.em.Write(buf[:n])
			s.mu.Unlock()
			s.markDirty()
		}
		if err != nil {
			return
		}
	}
}

// replyLoop forwards what the emulator wants to send to the program (key
// presses, pastes and replies to terminal queries) into the PTY.
func (s *session) replyLoop() {
	buf := make([]byte, 4096)
	for {
		n, err := s.em.Read(buf)
		if n > 0 {
			if _, werr := s.pty.Write(buf[:n]); werr != nil {
				// keep draining so the emulator never blocks on its pipe
				continue
			}
		}
		if err != nil {
			return
		}
	}
}

func (s *session) waitLoop() {
	err := s.cmd.Wait()
	code := 0
	if s.cmd.ProcessState != nil {
		code = s.cmd.ProcessState.ExitCode()
	} else if err != nil {
		code = -1
	}
	// Give the read loop a moment to drain the last output.
	time.Sleep(30 * time.Millisecond)
	close(s.closed)
	s.pty.Close()
	s.emitFrame()
	// Close the emulator's reply pipe directly: this ends replyLoop without
	// racing on the emulator's own closed flag.
	if c, ok := s.em.InputPipe().(io.Closer); ok {
		c.Close()
	}
	s.out.emit(map[string]any{"ev": "exit", "id": s.id, "code": code})
	s.done(code)
}

func (s *session) markDirty() {
	select {
	case s.dirty <- struct{}{}:
	default:
	}
}

func (s *session) frameLoop() {
	var last time.Time
	interval := frameInterval
	for {
		select {
		case <-s.closed:
			return
		case <-s.dirty:
		}
		wait := frameDelay
		if since := time.Since(last); since < interval && interval-since > wait {
			wait = interval - since
		}
		select {
		case <-s.closed:
			return
		case <-time.After(wait):
		}
		// Drop a pending signal: the frame below covers it.
		select {
		case <-s.dirty:
		default:
		}
		// Under a flood of output send fewer, bigger frames: the editor has
		// to insert every history line it is given.
		interval = frameInterval
		if s.emitFrame() > floodLines {
			interval = floodInterval
		}
		last = time.Now()
	}
}

func (s *session) resetSent() {
	s.sent = make([]row, s.rows)
	s.sentOK = make([]bool, s.rows)
}

// emitFrame sends the lines that scrolled into history and the screen rows
// that changed since the last frame. It returns the number of history lines.
func (s *session) emitFrame() int {
	s.mu.Lock()
	sb := s.em.Scrollback()
	sbLen := sb.Len()
	reset := false
	if epoch := sb.Epoch(); epoch != s.histEpoch {
		// the scrollback was cleared: the plugin starts its copy afresh
		s.histEpoch = epoch
		s.histTotal = sb.Total() - uint64(sbLen)
		reset = true
	}
	fresh := sb.Total() - s.histTotal
	s.histTotal = sb.Total()
	// Lines pushed and already trimmed again are simply gone.
	lost := 0
	if fresh > uint64(sbLen) {
		lost = int(fresh - uint64(sbLen))
		fresh = uint64(sbLen)
	}
	hist := make([]row, 0, fresh)
	for abs := sbLen - int(fresh); abs < sbLen; abs++ {
		r, _ := buildRow(0, s.cols, func(x int) *uv.Cell { return s.em.ScrollbackCellAt(x, abs) }, -1)
		hist = append(hist, r)
	}

	pos := s.em.CursorPosition()
	curVisible := !s.em.CursorHidden()
	curX := -1
	changed := []row{}
	for y := 0; y < s.rows; y++ {
		cx := -1
		if y == pos.Y && curVisible {
			cx = pos.X
		}
		r, cur := buildRow(y, s.cols, func(x int) *uv.Cell { return s.em.CellAt(x, y) }, cx)
		if cx >= 0 {
			curX = cur
		}
		if !s.sentOK[y] || !s.sent[y].equal(&r) {
			s.sent[y] = r
			s.sentOK[y] = true
			changed = append(changed, r)
		}
	}
	frame := map[string]any{
		"ev":   "frame",
		"id":   s.id,
		"rows": changed,
		"n":    s.rows,
		"cur":  map[string]any{"x": curX, "y": pos.Y, "vis": curVisible && curX >= 0},
		"alt":  s.em.IsAltScreen(),
	}
	if s.em.MouseTracking() {
		frame["mouse"] = true
	}
	if len(hist) > 0 {
		frame["hist"] = hist
	}
	if reset {
		frame["reset"] = true
	}
	if lost > 0 {
		frame["lost"] = lost
	}
	if len(s.images) > 0 {
		placed := []map[string]int{}
		for _, img := range s.images {
			if line := img.line - lost; line >= 0 && !reset {
				placed = append(placed, map[string]int{"i": img.id, "line": line})
			}
		}
		s.images = s.images[:0]
		if len(placed) > 0 {
			frame["img"] = placed
		}
	}
	s.mu.Unlock()
	s.out.emit(frame)
	return len(hist)
}

func (s *session) sendKey(key string, mods []string) {
	mod := parseMods(mods)
	s.mu.Lock()
	defer s.mu.Unlock()
	if seq, ok := encodeKey(key, mod); ok {
		s.em.SendText(seq)
		return
	}
	if ev, ok := keyEvent(key, mod); ok {
		s.em.SendKey(ev)
	}
}

// setFocus tells the program the terminal gained or lost focus, when it asked
// for focus events (mode 1004).
func (s *session) setFocus(focused bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if focused {
		s.em.Focus()
	} else {
		s.em.Blur()
	}
}

// parseNotify reads an OSC 9 or OSC 777 payload (with its number) as a
// notification. OSC 9 is iTerm2's "9;<message>"; ConEmu reuses OSC 9 with a
// numeric subcommand ("9;4;1;50" is a progress bar), and those are not
// notifications. OSC 777 is "777;notify;<title>;<body>".
func parseNotify(data []byte) (title, body string, ok bool) {
	cmd, rest, _ := strings.Cut(string(data), ";")
	switch cmd {
	case "9":
		i := 0
		for i < len(rest) && rest[i] >= '0' && rest[i] <= '9' {
			i++
		}
		if i > 0 && (i == len(rest) || rest[i] == ';') {
			return "", "", false
		}
		body = rest
	case "777":
		kind, args, _ := strings.Cut(rest, ";")
		if kind != "notify" {
			return "", "", false
		}
		title, body, _ = strings.Cut(args, ";")
	default:
		return "", "", false
	}
	title, body = clip(strings.TrimSpace(title)), clip(strings.TrimSpace(body))
	return title, body, title != "" || body != ""
}

func clip(s string) string {
	const max = 500
	if r := []rune(s); len(r) > max {
		return string(r[:max]) + "…"
	}
	return s
}

func (s *session) sendText(text string) {
	if text == "" {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.em.SendText(text)
}

func (s *session) paste(text string) {
	if text == "" {
		return
	}
	// Terminals send CR for line breaks in pasted text.
	text = strings.ReplaceAll(text, "\r\n", "\r")
	text = strings.ReplaceAll(text, "\n", "\r")
	s.mu.Lock()
	defer s.mu.Unlock()
	s.em.Paste(text)
}

func (s *session) resize(cols, rows int) {
	if cols < 2 || rows < 1 {
		return
	}
	s.mu.Lock()
	if cols != s.cols || rows != s.rows {
		s.cols, s.rows = cols, rows
		s.em.Resize(cols, rows)
		s.pty.Resize(cols, rows)
	}
	s.resetSent()
	s.mu.Unlock()
	s.markDirty()
}

// wheel hands mouse wheel movement to a full-screen program (pager, editor)
// on the alternate screen: as wheel events when it asked for the mouse,
// otherwise as arrow keys. On the main screen the plugin scrolls its own copy
// of the history, so there is nothing to do.
func (s *session) wheel(delta int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.em.IsAltScreen() || delta == 0 {
		return
	}
	n := min(abs(delta), 20)
	if s.em.MouseTracking() {
		x, y := s.mouseX, s.mouseY
		if x < 0 || y < 0 || x >= s.cols || y >= s.rows {
			x, y = s.cols/2, s.rows/2
		}
		button := uv.MouseWheelUp
		if delta < 0 {
			button = uv.MouseWheelDown
		}
		for i := 0; i < n; i++ {
			s.em.SendMouse(uv.MouseWheelEvent{X: x, Y: y, Button: button})
		}
		return
	}
	code := uv.KeyUp
	if delta < 0 {
		code = uv.KeyDown
	}
	for i := 0; i < n; i++ {
		s.em.SendKey(uv.KeyPressEvent{Code: code})
	}
}

// mouse sends a click (press and release) at a screen cell to a program
// that asked for mouse events. Sublime reports only the press of a click, so
// drags cannot be passed on.
func (s *session) mouse(x, y int, button string, mods []string) {
	b, ok := map[string]uv.MouseButton{
		"left":   uv.MouseLeft,
		"middle": uv.MouseMiddle,
		"right":  uv.MouseRight,
	}[button]
	if !ok {
		b = uv.MouseLeft
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.em.MouseTracking() {
		return
	}
	x = max(0, min(x, s.cols-1))
	y = max(0, min(y, s.rows-1))
	s.mouseX, s.mouseY = x, y
	m := uv.Mouse{X: x, Y: y, Button: b, Mod: parseMods(mods)}
	s.em.SendMouse(uv.MouseClickEvent(m))
	s.em.SendMouse(uv.MouseReleaseEvent(m))
}

func abs(n int) int {
	if n < 0 {
		return -n
	}
	return n
}

// refresh forces the next frame to carry every row.
func (s *session) refresh() {
	s.mu.Lock()
	s.resetSent()
	s.histEpoch = ^uint64(0) // resend the history too (as a reset)
	s.mu.Unlock()
	select {
	case <-s.closed:
		s.emitFrame()
	default:
		s.markDirty()
	}
}

// dump returns the scrollback plus the screen as plain text.
func (s *session) dump() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	var lines []string
	sbLen := s.em.ScrollbackLen()
	for y := 0; y < sbLen; y++ {
		lines = append(lines, plainLine(s.cols, func(x int) *uv.Cell { return s.em.ScrollbackCellAt(x, y) }))
	}
	for y := 0; y < s.rows; y++ {
		lines = append(lines, plainLine(s.cols, func(x int) *uv.Cell { return s.em.CellAt(x, y) }))
	}
	for len(lines) > 0 && lines[len(lines)-1] == "" {
		lines = lines[:len(lines)-1]
	}
	return strings.Join(lines, "\n") + "\n"
}

// cwd returns the working directory of the program on the PTY, or "" when
// the platform gives no cheap way to ask.
func (s *session) cwd() string {
	if s.cmd.Process == nil {
		return ""
	}
	pid := s.cmd.Process.Pid
	switch runtime.GOOS {
	case "linux":
		dir, err := os.Readlink(fmt.Sprintf("/proc/%d/cwd", pid))
		if err == nil {
			return dir
		}
	case "darwin":
		out, err := exec.Command("lsof", "-a", "-d", "cwd", "-p", strconv.Itoa(pid), "-Fn").Output()
		if err == nil {
			for _, line := range strings.Split(string(out), "\n") {
				if strings.HasPrefix(line, "n/") {
					return line[1:]
				}
			}
		}
	}
	return ""
}

func (s *session) kill() {
	s.killOnce.Do(func() {
		if s.cmd.Process != nil {
			if err := s.cmd.Process.Kill(); err != nil && !errors.Is(err, os.ErrProcessDone) {
				s.out.errorf(s.id, "kill: %v", err)
			}
		}
	})
}
