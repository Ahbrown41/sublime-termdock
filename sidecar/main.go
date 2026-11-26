// termdockd is the TermDock sidecar: it owns the PTYs, the VT emulation and the
// scrollback, and talks to the Sublime Text plugin over stdin/stdout using
// newline-delimited JSON. See ../docs/protocol.md.
package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"sync"
)

// version is overridden at release time with -ldflags "-X main.version=...".
var version = "0.1.0-dev"

// request is one command from the plugin.
type request struct {
	Op    string            `json:"op"`
	ID    string            `json:"id"`
	Cmd   []string          `json:"cmd,omitempty"`
	Env   map[string]string `json:"env,omitempty"`
	Cwd   string            `json:"cwd,omitempty"`
	Cols  int               `json:"cols,omitempty"`
	Rows  int               `json:"rows,omitempty"`
	Key   string            `json:"key,omitempty"`
	Mods  []string          `json:"mods,omitempty"`
	Text  string            `json:"text,omitempty"`
	Delta int               `json:"delta,omitempty"`
	// Mouse events: cell position on the screen (0-based) and the button.
	X      int    `json:"x,omitempty"`
	Y      int    `json:"y,omitempty"`
	Button string `json:"button,omitempty"`
	// Focused is the new focus state for a "focus" request.
	Focused bool `json:"focused,omitempty"`
	// Scrollback is the maximum number of scrollback lines to keep.
	Scrollback int `json:"scrollback,omitempty"`
}

// emitter serialises events to the plugin. Safe for concurrent use.
type emitter struct {
	mu sync.Mutex
	w  *bufio.Writer
}

func (e *emitter) emit(v any) {
	b, err := json.Marshal(v)
	if err != nil {
		return
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	e.w.Write(b)
	e.w.WriteByte('\n')
	e.w.Flush()
}

func (e *emitter) errorf(id, format string, args ...any) {
	e.emit(map[string]any{"ev": "error", "id": id, "msg": fmt.Sprintf(format, args...)})
}

type server struct {
	out      *emitter
	mu       sync.Mutex
	sessions map[string]*session
}

func (s *server) get(id string) *session {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.sessions[id]
}

func (s *server) remove(id string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.sessions, id)
}

func (s *server) handle(req request) {
	if req.Op == "spawn" {
		if req.ID == "" || len(req.Cmd) == 0 {
			s.out.errorf(req.ID, "spawn needs id and cmd")
			return
		}
		if s.get(req.ID) != nil {
			s.out.errorf(req.ID, "session already exists")
			return
		}
		sess, err := newSession(req, s.out, func() { s.remove(req.ID) })
		if err != nil {
			s.out.errorf(req.ID, "spawn failed: %v", err)
			s.out.emit(map[string]any{"ev": "exit", "id": req.ID, "code": -1})
			return
		}
		s.mu.Lock()
		s.sessions[req.ID] = sess
		s.mu.Unlock()
		return
	}

	sess := s.get(req.ID)
	if sess == nil {
		s.out.errorf(req.ID, "no such session")
		return
	}
	switch req.Op {
	case "key":
		sess.sendKey(req.Key, req.Mods)
	case "text":
		sess.sendText(req.Text)
	case "paste":
		sess.paste(req.Text)
	case "resize":
		sess.resize(req.Cols, req.Rows)
	case "wheel":
		sess.wheel(req.Delta)
	case "mouse":
		sess.mouse(req.X, req.Y, req.Button, req.Mods)
	case "focus":
		sess.setFocus(req.Focused)
	case "cwd":
		s.out.emit(map[string]any{"ev": "cwd", "id": req.ID, "cwd": sess.cwd(), "asked": true})
	case "refresh":
		sess.refresh()
	case "dump":
		s.out.emit(map[string]any{"ev": "dump", "id": req.ID, "text": sess.dump()})
	case "kill":
		sess.kill()
	default:
		s.out.errorf(req.ID, "unknown op %q", req.Op)
	}
}

func (s *server) shutdown() {
	s.mu.Lock()
	all := make([]*session, 0, len(s.sessions))
	for _, sess := range s.sessions {
		all = append(all, sess)
	}
	s.mu.Unlock()
	for _, sess := range all {
		sess.kill()
	}
}

func serve(in io.Reader, out io.Writer) {
	srv := &server{
		out:      &emitter{w: bufio.NewWriter(out)},
		sessions: map[string]*session{},
	}
	srv.out.emit(map[string]any{"ev": "hello", "version": version})

	r := bufio.NewReaderSize(in, 1<<20)
	for {
		line, err := r.ReadBytes('\n')
		if len(line) > 1 {
			var req request
			if jerr := json.Unmarshal(line, &req); jerr != nil {
				srv.out.errorf("", "bad request: %v", jerr)
			} else {
				srv.handle(req)
			}
		}
		if err != nil {
			break // stdin closed: the editor went away
		}
	}
	srv.shutdown()
}

func main() {
	if len(os.Args) > 1 && (os.Args[1] == "--version" || os.Args[1] == "-v") {
		fmt.Println("termdockd", version)
		return
	}
	serve(os.Stdin, os.Stdout)
}
