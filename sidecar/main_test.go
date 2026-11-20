package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"os/exec"
	"runtime"
	"strings"
	"testing"
	"time"

	uv "github.com/charmbracelet/ultraviolet"
	"github.com/charmbracelet/x/vt"
)

// harness drives a server over in-memory pipes and keeps a model of the screen
// the way the plugin does.
type harness struct {
	t      *testing.T
	in     *io.PipeWriter
	events chan map[string]any
	rows   map[int]map[string]any
	last   map[string]any
	hist   []string
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	go func() {
		serve(inR, outW)
		outW.Close()
	}()
	h := &harness{t: t, in: inW, events: make(chan map[string]any, 1024), rows: map[int]map[string]any{}}
	go func() {
		sc := bufio.NewScanner(outR)
		sc.Buffer(make([]byte, 1<<20), 1<<24)
		for sc.Scan() {
			var ev map[string]any
			if err := json.Unmarshal(sc.Bytes(), &ev); err == nil {
				h.events <- ev
			}
		}
		close(h.events)
	}()
	t.Cleanup(func() { inW.Close() })
	return h
}

func (h *harness) send(v map[string]any) {
	h.t.Helper()
	b, _ := json.Marshal(v)
	if _, err := h.in.Write(append(b, '\n')); err != nil {
		h.t.Fatalf("send: %v", err)
	}
}

// until consumes events until pred returns true.
func (h *harness) until(what string, pred func(ev map[string]any) bool) map[string]any {
	h.t.Helper()
	deadline := time.After(10 * time.Second)
	for {
		select {
		case ev, ok := <-h.events:
			if !ok {
				h.t.Fatalf("stream closed waiting for %s", what)
			}
			if ev["ev"] == "frame" {
				h.last = ev
				if ev["reset"] == true {
					h.hist = nil
				}
				if lines, ok := ev["hist"].([]any); ok {
					for _, r := range lines {
						h.hist = append(h.hist, r.(map[string]any)["t"].(string))
					}
				}
				for _, r := range ev["rows"].([]any) {
					m := r.(map[string]any)
					h.rows[int(m["y"].(float64))] = m
				}
			}
			if pred(ev) {
				return ev
			}
		case <-deadline:
			h.t.Fatalf("timeout waiting for %s; screen:\n%s", what, h.screen())
		}
	}
}

func (h *harness) screen() string {
	var sb strings.Builder
	for y := 0; y < 40; y++ {
		if r, ok := h.rows[y]; ok {
			sb.WriteString(r["t"].(string))
		}
		sb.WriteByte('\n')
	}
	return sb.String()
}

func (h *harness) untilScreen(substr string) {
	h.t.Helper()
	h.until("screen to contain "+substr, func(map[string]any) bool {
		return strings.Contains(h.screen(), substr)
	})
}

func needShell(t *testing.T) string {
	t.Helper()
	if runtime.GOOS == "windows" {
		t.Skip("PTY tests need a POSIX shell")
	}
	sh, err := exec.LookPath("sh")
	if err != nil {
		t.Skip("no sh")
	}
	return sh
}

func spawnSh(t *testing.T, h *harness) {
	sh := needShell(t)
	h.until("hello", func(ev map[string]any) bool { return ev["ev"] == "hello" })
	h.send(map[string]any{"op": "spawn", "id": "1", "cmd": []string{sh}, "cols": 60, "rows": 10,
		"env": map[string]string{"PS1": "$ ", "ENV": ""}})
	h.untilScreen("$")
}

func TestEchoColourAndExit(t *testing.T) {
	h := newHarness(t)
	spawnSh(t, h)

	h.send(map[string]any{"op": "text", "id": "1", "text": `printf 'A\033[31mRED\033[0m \033[38;2;1;2;3;48;5;200mTC\033[0m\n'` + "\r"})
	h.untilScreen("ARED TC")

	var found map[string]any
	for _, r := range h.rows {
		if strings.HasPrefix(r["t"].(string), "ARED TC") {
			found = r
		}
	}
	runs := found["r"].([]any)
	if len(runs) != 2 {
		t.Fatalf("want 2 runs, got %v", runs)
	}
	want0 := []any{1.0, 3.0, "1", "", 0.0}
	want1 := []any{5.0, 2.0, "#010203", "#ff00d7", 0.0}
	if fmt.Sprint(runs[0]) != fmt.Sprint(want0) || fmt.Sprint(runs[1]) != fmt.Sprint(want1) {
		t.Fatalf("runs = %v", runs)
	}

	h.send(map[string]any{"op": "text", "id": "1", "text": "exit 3\r"})
	ev := h.until("exit", func(ev map[string]any) bool { return ev["ev"] == "exit" })
	if ev["code"].(float64) != 3 {
		t.Fatalf("exit code = %v", ev["code"])
	}
}

func TestKeysScrollbackAndDump(t *testing.T) {
	h := newHarness(t)
	spawnSh(t, h)

	// ctrl+c discards the half-typed line
	h.send(map[string]any{"op": "text", "id": "1", "text": "echo nope"})
	h.untilScreen("echo nope")
	h.send(map[string]any{"op": "key", "id": "1", "key": "c", "mods": []string{"ctrl"}})
	// wait for the fresh prompt: the tty discards queued input on SIGINT
	h.untilScreen("^C\n$")
	h.send(map[string]any{"op": "text", "id": "1", "text": "i=0; while [ $i -lt 40 ]; do echo line$i; i=$((i+1)); done"})
	h.send(map[string]any{"op": "key", "id": "1", "key": "enter"})
	h.untilScreen("line39")
	if strings.Contains(h.screen(), "line5\n") {
		t.Fatalf("line5 should have scrolled off:\n%s", h.screen())
	}
	// everything that scrolled off arrived, in order, as history lines
	joined := strings.Join(h.hist, "\n") + "\n"
	if !strings.Contains(joined, "line0\nline1\nline2\n") || len(h.hist) < 30 {
		t.Fatalf("history = %q", h.hist)
	}
	for i, line := range h.hist {
		if i > 0 && line == h.hist[i-1] && strings.HasPrefix(line, "line") {
			t.Fatalf("history line sent twice: %q", line)
		}
	}

	// a refresh resends the whole history as a reset
	before := len(h.hist)
	h.send(map[string]any{"op": "refresh", "id": "1"})
	h.until("reset frame", func(ev map[string]any) bool { return ev["ev"] == "frame" && ev["reset"] == true })
	if len(h.hist) != before {
		t.Fatalf("history after refresh = %d lines, want %d", len(h.hist), before)
	}

	// clearing the scrollback (CSI 3 J) resets the plugin's copy
	h.send(map[string]any{"op": "text", "id": "1", "text": "printf '\\033[3J'\r"})
	h.until("cleared", func(ev map[string]any) bool { return ev["ev"] == "frame" && ev["reset"] == true })
	if len(h.hist) > 3 {
		t.Fatalf("history after clear = %q", h.hist)
	}
	h.send(map[string]any{"op": "text", "id": "1", "text": "i=0; while [ $i -lt 40 ]; do echo line$i; i=$((i+1)); done\r"})
	h.untilScreen("line39")

	h.send(map[string]any{"op": "dump", "id": "1"})
	ev := h.until("dump", func(ev map[string]any) bool { return ev["ev"] == "dump" })
	text := ev["text"].(string)
	if !strings.Contains(text, "line0\n") || !strings.Contains(text, "line39\n") || strings.Contains(text, "nope\nnope") {
		t.Fatalf("dump = %q", text)
	}

	// the shell's working directory can be asked for
	if runtime.GOOS == "linux" {
		h.send(map[string]any{"op": "text", "id": "1", "text": "cd /tmp\r"})
		h.until("cwd", func(ev map[string]any) bool {
			if ev["ev"] != "cwd" {
				h.send(map[string]any{"op": "cwd", "id": "1"})
				time.Sleep(20 * time.Millisecond)
				return false
			}
			return ev["cwd"] == "/tmp"
		})
	}

	// on the alternate screen the wheel becomes arrow keys
	h.send(map[string]any{"op": "text", "id": "1", "text": "printf '\\033[?1049h'; cat -v\r"})
	h.until("alt screen", func(ev map[string]any) bool { return ev["ev"] == "frame" && ev["alt"] == true })
	h.send(map[string]any{"op": "wheel", "id": "1", "delta": 2})
	h.untilScreen("^[[A^[[A")
	h.send(map[string]any{"op": "key", "id": "1", "key": "c", "mods": []string{"ctrl"}})
	h.untilScreen("^C\n$") // the tty drops input queued behind the interrupt
	h.send(map[string]any{"op": "text", "id": "1", "text": "printf '\\033[?1049l'\r"})
	h.until("main screen", func(ev map[string]any) bool { return ev["ev"] == "frame" && ev["alt"] == false })

	// resize triggers a full repaint at the new size
	h.rows = map[int]map[string]any{}
	h.send(map[string]any{"op": "resize", "id": "1", "cols": 40, "rows": 5})
	h.until("resized frame", func(ev map[string]any) bool { return ev["ev"] == "frame" && ev["n"].(float64) == 5 })
	h.send(map[string]any{"op": "text", "id": "1", "text": "stty size\r"})
	h.untilScreen("5 40")

	h.send(map[string]any{"op": "kill", "id": "1"})
	h.until("exit", func(ev map[string]any) bool { return ev["ev"] == "exit" })
}

func TestSpawnFailure(t *testing.T) {
	h := newHarness(t)
	h.send(map[string]any{"op": "spawn", "id": "x", "cmd": []string{"definitely-not-a-real-binary"}})
	h.until("error", func(ev map[string]any) bool { return ev["ev"] == "error" })
	h.until("exit", func(ev map[string]any) bool { return ev["ev"] == "exit" && ev["id"] == "x" })
}

func TestBuildRowWideAndCursor(t *testing.T) {
	em := vt.NewEmulator(20, 2)
	go io.Copy(io.Discard, em)
	em.WriteString("a\x1b[1;4m世界\x1b[0mb")
	r, cur := buildRow(0, 20, func(x int) *uv.Cell { return em.CellAt(x, 0) }, 6)
	if r.Text != "a世界b " {
		t.Fatalf("text = %q", r.Text)
	}
	if cur != 4 {
		t.Fatalf("cursor = %d", cur)
	}
	if len(r.Runs) != 1 || r.Runs[0] != (run{1, 2, "", "", attrBold | attrUnderline}) {
		t.Fatalf("runs = %+v", r.Runs)
	}
	// a cursor on the second half of a wide character maps to that character
	_, cur = buildRow(0, 20, func(x int) *uv.Cell { return em.CellAt(x, 0) }, 2)
	if cur != 1 {
		t.Fatalf("cursor on wide tail = %d", cur)
	}
}

func TestEncodeKey(t *testing.T) {
	cases := []struct {
		key  string
		mods []string
		want string
	}{
		{"right", []string{"ctrl"}, "\x1b[1;5C"},
		{"left", []string{"ctrl", "shift"}, "\x1b[1;6D"},
		{"delete", []string{"shift"}, "\x1b[3;2~"},
		{"tab", []string{"shift"}, "\x1b[Z"},
		{"f5", []string{"ctrl"}, "\x1b[15;5~"},
		{"enter", []string{"alt"}, "\x1b\r"},
	}
	for _, c := range cases {
		got, ok := encodeKey(c.key, parseMods(c.mods))
		if !ok || got != c.want {
			t.Errorf("%s+%v = %q (ok=%v), want %q", c.key, c.mods, got, ok, c.want)
		}
	}
	if _, ok := encodeKey("up", 0); ok {
		t.Error("plain up should be left to the emulator (cursor key mode)")
	}
}
