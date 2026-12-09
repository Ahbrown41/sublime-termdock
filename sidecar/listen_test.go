package main

import (
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// startListener runs listen on a fresh socket and returns its path and a
// channel that is closed when listen returns.
func startListener(t *testing.T, grace time.Duration) (string, chan struct{}) {
	t.Helper()
	needShell(t)
	// Unix socket paths are limited to ~104 bytes: keep this one short.
	dir, err := os.MkdirTemp("", "td")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	path := filepath.Join(dir, "s")
	done := make(chan struct{})
	go func() {
		if err := listen(path, grace); err != nil {
			t.Errorf("listen: %v", err)
		}
		close(done)
	}()
	return path, done
}

func dial(t *testing.T, path string) *harness {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		c, err := net.Dial("unix", path)
		if err == nil {
			h := harnessOn(t, c, c)
			ev := h.until("hello", func(ev map[string]any) bool { return ev["ev"] == "hello" })
			if ev["protocol"] != float64(protocol) || ev["pid"] != float64(os.Getpid()) {
				t.Fatalf("hello = %v", ev)
			}
			return h
		}
		if time.Now().After(deadline) {
			t.Fatalf("dial %s: %v", path, err)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func sessionsEvent(h *harness) []any {
	h.send(map[string]any{"op": "list"})
	ev := h.until("sessions", func(ev map[string]any) bool { return ev["ev"] == "sessions" })
	return ev["sessions"].([]any)
}

// Programs keep running while the plugin is away (a plugin reload), and a
// reconnecting plugin can list them and get their screens back.
func TestListenSurvivesReconnect(t *testing.T) {
	path, done := startListener(t, 5*time.Second)
	h := dial(t, path)
	h.send(map[string]any{"op": "spawn", "id": "1", "cmd": []string{"sh"}, "cols": 40, "rows": 6,
		"env": map[string]string{"PS1": "$ ", "ENV": ""}})
	h.send(map[string]any{"op": "spawn", "id": "2", "cmd": []string{"sh", "-c", "sleep 0.3; exit 7"}})
	h.untilScreen("$")
	h.send(map[string]any{"op": "text", "id": "1", "text": "echo before-reload\r"})
	h.untilScreen("\nbefore-reload")
	h.in.Close()

	time.Sleep(800 * time.Millisecond) // session 2 ends while nobody is attached
	h = dial(t, path)
	got := sessionsEvent(h)
	if len(got) != 2 {
		t.Fatalf("sessions = %v", got)
	}
	if s1 := got[0].(map[string]any); s1["id"] != "1" || s1["exited"] != nil {
		t.Fatalf("session 1 = %v", s1)
	}
	if s2 := got[1].(map[string]any); s2["id"] != "2" || s2["exited"] != true || s2["code"] != float64(7) {
		t.Fatalf("session 2 = %v", s2)
	}
	h.send(map[string]any{"op": "refresh", "id": "1"})
	h.until("refreshed screen", func(ev map[string]any) bool {
		return ev["ev"] == "frame" && ev["id"] == "1" && ev["reset"] == true
	})
	if !strings.Contains(h.screen(), "\nbefore-reload") {
		t.Fatalf("refreshed screen lacks earlier output:\n%s", h.screen())
	}
	// still a live shell
	h.send(map[string]any{"op": "text", "id": "1", "text": "echo after-reload\r"})
	h.untilScreen("\nafter-reload")

	// the plugin forgets the ended session
	h.send(map[string]any{"op": "kill", "id": "2"})
	if got := sessionsEvent(h); len(got) != 1 {
		t.Fatalf("after forgetting 2: %v", got)
	}

	// a second plugin connection replaces the first
	h2 := dial(t, path)
	if got := sessionsEvent(h2); len(got) != 1 {
		t.Fatalf("second connection sees %v", got)
	}
	h2.send(map[string]any{"op": "shutdown"})
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("listen did not stop on shutdown")
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("socket left behind: %v", err)
	}
}

// With nobody reconnecting, the sidecar gives up after the grace period.
func TestListenGraceExpires(t *testing.T) {
	path, done := startListener(t, 300*time.Millisecond)
	h := dial(t, path)
	h.send(map[string]any{"op": "spawn", "id": "1", "cmd": []string{"sh", "-c", "exec sleep 30"}})
	h.send(map[string]any{"op": "list"})
	h.until("sessions", func(ev map[string]any) bool { return ev["ev"] == "sessions" })
	h.in.Close()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("listen did not stop after the grace period")
	}
}
