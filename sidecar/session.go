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

	defaultScrollback = 10000
)

type session struct {
	id   string
	out  *emitter
	pty  pty.Pty
	cmd  *pty.Cmd
	done func()

	mu     sync.Mutex // guards em, cols, rows, offset, sent, lastSb
	em     *vt.Emulator
	cols   int
	rows   int
	offset int   // lines scrolled back from the live screen
	lastSb int   // scrollback length at the last frame
	sent   []row // rows as last sent to the plugin (nil entry = unknown)
	sentOK []bool

	dirty    chan struct{}
	closed   chan struct{}
	killOnce sync.Once
}

func newSession(req request, out *emitter, done func()) (*session, error) {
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
		AltScreen: func(bool) { s.offset = 0 },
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
	s.done()
}

func (s *session) markDirty() {
	select {
	case s.dirty <- struct{}{}:
	default:
	}
}

func (s *session) frameLoop() {
	var last time.Time
	for {
		select {
		case <-s.closed:
			return
		case <-s.dirty:
		}
		wait := frameDelay
		if since := time.Since(last); since < frameInterval && frameInterval-since > wait {
			wait = frameInterval - since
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
		s.emitFrame()
		last = time.Now()
	}
}

func (s *session) resetSent() {
	s.sent = make([]row, s.rows)
	s.sentOK = make([]bool, s.rows)
}

// emitFrame sends the rows that changed since the last frame.
func (s *session) emitFrame() {
	s.mu.Lock()
	sbLen := s.em.ScrollbackLen()
	// Keep the viewport anchored while scrolled back and output arrives.
	if s.offset > 0 && sbLen > s.lastSb {
		s.offset += sbLen - s.lastSb
	}
	if s.offset > sbLen {
		s.offset = sbLen
	}
	s.lastSb = sbLen

	pos := s.em.CursorPosition()
	curVisible := !s.em.CursorHidden()
	top := sbLen - s.offset // absolute index of the first visible line
	curRow := pos.Y + s.offset
	curX := -1

	var changed []row
	for y := 0; y < s.rows; y++ {
		abs := top + y
		var cellAt func(x int) *uv.Cell
		if abs < sbLen {
			cellAt = func(x int) *uv.Cell { return s.em.ScrollbackCellAt(x, abs) }
		} else {
			sy := abs - sbLen
			cellAt = func(x int) *uv.Cell { return s.em.CellAt(x, sy) }
		}
		cx := -1
		if y == curRow && curVisible {
			cx = pos.X
		}
		r, cur := buildRow(y, s.cols, cellAt, cx)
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
		"cur":  map[string]any{"x": curX, "y": curRow, "vis": curVisible && curX >= 0 && curRow < s.rows},
		"sb":   sbLen,
		"off":  s.offset,
		"alt":  s.em.IsAltScreen(),
	}
	s.mu.Unlock()
	if changed == nil {
		frame["rows"] = []row{}
	}
	s.out.emit(frame)
}

func (s *session) snapToBottom() {
	if s.offset != 0 {
		s.offset = 0
		s.markDirty()
	}
}

func (s *session) sendKey(key string, mods []string) {
	mod := parseMods(mods)
	s.mu.Lock()
	defer s.mu.Unlock()
	s.snapToBottom()
	if seq, ok := encodeKey(key, mod); ok {
		s.em.SendText(seq)
		return
	}
	if ev, ok := keyEvent(key, mod); ok {
		s.em.SendKey(ev)
	}
}

func (s *session) sendText(text string) {
	if text == "" {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.snapToBottom()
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
	s.snapToBottom()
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

func (s *session) scroll(delta int, to *int, wheel bool) {
	s.mu.Lock()
	if s.em.IsAltScreen() {
		// No scrollback on the alternate screen: let the wheel drive the
		// program (pagers, editors) with arrow keys instead.
		if wheel && delta != 0 {
			code, n := uv.KeyUp, delta
			if delta < 0 {
				code, n = uv.KeyDown, -delta
			}
			for i := 0; i < min(n, 20); i++ {
				s.em.SendKey(uv.KeyPressEvent{Code: code})
			}
		}
		s.mu.Unlock()
		return
	}
	off := s.offset + delta
	if to != nil {
		off = *to
	}
	if max := s.em.ScrollbackLen(); off > max {
		off = max
	}
	if off < 0 {
		off = 0
	}
	s.offset = off
	s.mu.Unlock()
	s.markDirty()
}

// refresh forces the next frame to carry every row.
func (s *session) refresh() {
	s.mu.Lock()
	s.resetSent()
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
