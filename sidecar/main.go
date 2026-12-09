// termdockd is the TermDock sidecar: it owns the PTYs, the VT emulation and the
// scrollback, and talks to the Sublime Text plugin using newline-delimited
// JSON, over stdin/stdout or (with --listen) a Unix socket that lets the
// terminals outlive a plugin reload. See ../docs/protocol.md.
package main

import (
	"bufio"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"time"
)

// version is overridden at release time with -ldflags "-X main.version=...".
var version = "0.1.0-dev"

// protocol is bumped whenever requests or events change incompatibly. The
// plugin checks it in the hello event, so a stale sidecar binary (or one
// still running from before an upgrade) is caught instead of half working.
const protocol = 2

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

// emitter serialises events to the plugin. Safe for concurrent use. With no
// plugin attached (between a disconnect and a reconnect) events are dropped:
// the plugin asks for a full refresh when it comes back.
type emitter struct {
	mu    sync.Mutex
	w     *bufio.Writer
	token int // which attachment w belongs to
}

func (e *emitter) emit(v any) {
	b, err := json.Marshal(v)
	if err != nil {
		return
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.w == nil {
		return
	}
	e.w.Write(b)
	e.w.WriteByte('\n')
	e.w.Flush()
}

// attach sends events to w from now on, starting with first. It returns a
// token for detach.
func (e *emitter) attach(w io.Writer, first any) int {
	b, _ := json.Marshal(first)
	e.mu.Lock()
	defer e.mu.Unlock()
	e.token++
	e.w = bufio.NewWriterSize(w, 64*1024)
	e.w.Write(b)
	e.w.WriteByte('\n')
	e.w.Flush()
	return e.token
}

// detach stops sending events, unless a newer attachment replaced token's.
func (e *emitter) detach(token int) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.token == token {
		e.w = nil
	}
}

func (e *emitter) attached() bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.w != nil
}

func (e *emitter) errorf(id, format string, args ...any) {
	e.emit(map[string]any{"ev": "error", "id": id, "msg": fmt.Sprintf(format, args...)})
}

type server struct {
	out      *emitter
	mu       sync.Mutex
	sessions map[string]*session
	quit     chan struct{} // closed by a "shutdown" request
	quitOnce sync.Once
}

func newServer() *server {
	return &server{out: &emitter{}, sessions: map[string]*session{}, quit: make(chan struct{})}
}

func (s *server) hello() map[string]any {
	return map[string]any{"ev": "hello", "version": version, "protocol": protocol, "pid": os.Getpid()}
}

func (s *server) get(id string) *session {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.sessions[id]
}

// exited is called when a session's program ends. With a plugin attached it
// saw the exit event, so the session is forgotten. Without one the session
// is kept (with its final screen) so a reconnecting plugin can still show it;
// the plugin forgets it with "kill".
func (s *server) exited(id string, sess *session, code int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.sessions[id] != sess {
		return
	}
	if s.out.attached() {
		delete(s.sessions, id)
		return
	}
	sess.exitCode = code
	sess.exited = true
}

func (s *server) list() []map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := []map[string]any{}
	for id, sess := range s.sessions {
		item := map[string]any{"id": id}
		if sess.exited {
			item["exited"] = true
			item["code"] = sess.exitCode
		}
		out = append(out, item)
	}
	sort.Slice(out, func(i, j int) bool { return out[i]["id"].(string) < out[j]["id"].(string) })
	return out
}

func (s *server) handle(req request) {
	switch req.Op {
	case "spawn":
		s.spawn(req)
		return
	case "list":
		s.out.emit(map[string]any{"ev": "sessions", "sessions": s.list()})
		return
	case "shutdown":
		s.quitOnce.Do(func() { close(s.quit) })
		return
	}

	s.mu.Lock()
	sess := s.sessions[req.ID]
	exited := sess != nil && sess.exited
	s.mu.Unlock()
	if sess == nil {
		s.out.errorf(req.ID, "no such session")
		return
	}
	if exited {
		// Kept only so a reconnecting plugin could see how it ended.
		switch req.Op {
		case "refresh":
			sess.refresh()
		case "dump":
			s.out.emit(map[string]any{"ev": "dump", "id": req.ID, "text": sess.dump()})
		case "kill":
			s.mu.Lock()
			delete(s.sessions, req.ID)
			s.mu.Unlock()
		}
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

func (s *server) spawn(req request) {
	if req.ID == "" || len(req.Cmd) == 0 {
		s.out.errorf(req.ID, "spawn needs id and cmd")
		return
	}
	if s.get(req.ID) != nil {
		s.out.errorf(req.ID, "session already exists")
		return
	}
	var sess *session
	ready := make(chan struct{})
	sess, err := newSession(req, s.out, func(code int) {
		<-ready
		s.exited(req.ID, sess, code)
	})
	if err != nil {
		s.out.errorf(req.ID, "spawn failed: %v", err)
		s.out.emit(map[string]any{"ev": "exit", "id": req.ID, "code": -1})
		return
	}
	s.mu.Lock()
	s.sessions[req.ID] = sess
	s.mu.Unlock()
	close(ready)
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

// readRequests handles requests from r until it ends or a shutdown is asked for.
func (s *server) readRequests(r io.Reader) {
	br := bufio.NewReaderSize(r, 1<<20)
	for {
		line, err := br.ReadBytes('\n')
		if len(line) > 1 {
			var req request
			if jerr := json.Unmarshal(line, &req); jerr != nil {
				s.out.errorf("", "bad request: %v", jerr)
			} else {
				s.handle(req)
			}
		}
		if err != nil {
			return
		}
		select {
		case <-s.quit:
			return
		default:
		}
	}
}

// serve talks to one plugin over in/out and kills every program when in
// closes (the editor went away).
func serve(in io.Reader, out io.Writer) {
	srv := newServer()
	srv.out.attach(out, srv.hello())
	srv.readRequests(in)
	srv.shutdown()
}

// listen serves plugins that connect to a Unix socket, one at a time (a new
// connection replaces the old one). Programs keep running while no plugin is
// connected, for up to grace; then, or on a "shutdown" request, they are
// killed and listen returns.
func listen(path string, grace time.Duration) error {
	os.Remove(path) // a stale socket from a crashed sidecar
	ln, err := net.Listen("unix", path)
	if err != nil {
		return err
	}
	os.Chmod(path, 0o600)
	defer os.Remove(filepath.Dir(path)) // only goes if empty (a private temp folder)
	defer os.Remove(path)
	defer ln.Close()
	srv := newServer()
	defer srv.shutdown()

	conns := make(chan net.Conn)
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			conns <- c
		}
	}()
	gone := make(chan net.Conn)
	var current net.Conn
	idle := time.NewTimer(grace)
	defer idle.Stop()
	for {
		select {
		case c := <-conns:
			if current != nil {
				current.Close()
			}
			current = c
			idle.Stop()
			go func(c net.Conn) {
				token := srv.out.attach(c, srv.hello())
				srv.readRequests(c)
				srv.out.detach(token)
				c.Close()
				gone <- c
			}(c)
		case c := <-gone:
			if c == current {
				current = nil
				idle.Reset(grace)
			}
		case <-idle.C:
			return nil
		case <-srv.quit:
			if current != nil {
				current.Close()
			}
			return nil
		}
	}
}

func main() {
	if len(os.Args) > 1 && os.Args[1] == "-v" {
		os.Args[1] = "--version"
	}
	showVersion := flag.Bool("version", false, "print the version and exit")
	socket := flag.String("listen", "", "serve on this Unix socket instead of stdin/stdout")
	grace := flag.Duration("grace", 60*time.Second, "with --listen: how long programs outlive a disconnected plugin")
	flag.Parse()
	if *showVersion {
		fmt.Println("termdockd", version, "protocol", protocol)
		return
	}
	if *socket != "" {
		if err := listen(*socket, *grace); err != nil {
			fmt.Fprintln(os.Stderr, "termdockd:", err)
			os.Exit(1)
		}
		return
	}
	serve(os.Stdin, os.Stdout)
}
