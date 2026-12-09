package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	uv "github.com/charmbracelet/ultraviolet"
	"github.com/charmbracelet/x/vt"
)

// harness drives a server over in-memory pipes and keeps a model of the screen
// the way the plugin does.
type harness struct {
	t      *testing.T
	in     io.WriteCloser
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
	return harnessOn(t, inW, outR)
}

// harnessOn drives whatever server reads requests from in and writes events to out.
func harnessOn(t *testing.T, in io.WriteCloser, out io.Reader) *harness {
	t.Helper()
	h := &harness{t: t, in: in, events: make(chan map[string]any, 1024), rows: map[int]map[string]any{}}
	go func() {
		sc := bufio.NewScanner(out)
		sc.Buffer(make([]byte, 1<<20), 1<<24)
		for sc.Scan() {
			var ev map[string]any
			if err := json.Unmarshal(sc.Bytes(), &ev); err == nil {
				h.events <- ev
			}
		}
		close(h.events)
	}()
	t.Cleanup(func() { in.Close() })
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
	// wait for the fresh prompt: the tty discards queued input on SIGINT.
	// Whether "^C" is echoed depends on the shell and OS.
	h.until("prompt after ctrl+c", func(map[string]any) bool {
		s := h.screen()
		return strings.Contains(s, "^C\n$") || strings.Contains(s, "nope\n$")
	})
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
		{"enter", nil, "\r"},
		{"tab", []string{"alt", "shift"}, "\x1b\x1b[Z"},
		{"backspace", []string{"ctrl"}, "\x08"},
		{"PageUp", []string{"Alt", "Ctrl"}, "\x1b[5;7~"},
		{"home", []string{"shift", "alt", "ctrl"}, "\x1b[1;8H"},
		{"f1", []string{"shift"}, "\x1b[1;2P"},
		{"@", []string{"ctrl"}, "\x00"},
		{" ", []string{"ctrl"}, "\x00"},
		{"[", []string{"ctrl"}, "\x1b"},
		{"\\", []string{"ctrl"}, "\x1c"},
		{"]", []string{"ctrl", "alt"}, "\x1b\x1d"},
		{"6", []string{"ctrl"}, "\x1e"},
		{"/", []string{"ctrl"}, "\x1f"},
		{"?", []string{"ctrl"}, "\x7f"},
	}
	for _, c := range cases {
		got, ok := encodeKey(c.key, parseMods(c.mods))
		if !ok || got != c.want {
			t.Errorf("%s+%v = %q (ok=%v), want %q", c.key, c.mods, got, ok, c.want)
		}
	}
	for _, k := range []struct {
		key  string
		mods []string
	}{{"up", nil}, {"up", []string{"alt"}}, {"a", []string{"ctrl"}}, {"x", nil}, {"up", []string{"bogus"}}} {
		if seq, ok := encodeKey(k.key, parseMods(k.mods)); ok {
			t.Errorf("%s+%v = %q: should be left to the emulator", k.key, k.mods, seq)
		}
	}
}

func TestKeyEvent(t *testing.T) {
	if ev, ok := keyEvent("Escape", uv.ModCtrl); !ok || ev.Code != uv.KeyEscape || ev.Mod != uv.ModCtrl {
		t.Errorf("Escape = %+v %v", ev, ok)
	}
	if ev, ok := keyEvent("A", 0); !ok || ev.Code != 'a' {
		t.Errorf("A = %+v %v (letters are sent lower case, shift comes from mods)", ev, ok)
	}
	if ev, ok := keyEvent("é", 0); !ok || ev.Code != 'é' {
		t.Errorf("é = %+v %v", ev, ok)
	}
	if _, ok := keyEvent("notakey", 0); ok {
		t.Error("unknown key names must be rejected")
	}
}

func TestRowEqual(t *testing.T) {
	a := row{Text: "ab", Runs: []run{{0, 1, "1", "", 0}}, Links: []link{{0, 1, "u"}}}
	same := row{Text: "ab", Runs: []run{{0, 1, "1", "", 0}}, Links: []link{{0, 1, "u"}}}
	if !a.equal(&same) {
		t.Fatal("identical rows differ")
	}
	for _, b := range []row{
		{Text: "ax", Runs: a.Runs, Links: a.Links},
		{Text: "ab", Runs: []run{{0, 1, "2", "", 0}}, Links: a.Links},
		{Text: "ab", Runs: a.Runs, Links: []link{{0, 1, "v"}}},
		{Text: "ab", Runs: a.Runs},
	} {
		if a.equal(&b) {
			t.Errorf("%+v equals %+v", a, b)
		}
	}
	// link URLs are JSON-escaped
	got, _ := json.Marshal(link{1, 2, "a\"b"})
	if string(got) != `[1,2,"a\"b"]` {
		t.Errorf("link json = %s", got)
	}
}

func TestBuildRowLinks(t *testing.T) {
	em := vt.NewEmulator(30, 1)
	go io.Copy(io.Discard, em)
	url := "https://example.com/?a=1;b=2"
	em.WriteString("\x1b]8;;" + url + "\x1b\\see\x1b]8;;\x1b\\ \x1b]8;id=x;file:///tmp/a b\x1b\\世x\x1b]8;;\x1b\\   ")
	r, _ := buildRow(0, 30, func(x int) *uv.Cell { return em.CellAt(x, 0) }, -1)
	want := []link{{0, 3, url}, {4, 2, "file:///tmp/a b"}}
	if r.Text != "see 世x" || len(r.Links) != 2 || r.Links[0] != want[0] || r.Links[1] != want[1] {
		t.Fatalf("row = %q links = %+v", r.Text, r.Links)
	}
	b, _ := json.Marshal(r)
	if !strings.Contains(string(b), `"l":[[0,3,"https://example.com/?a=1;b=2"],[4,2,"file:///tmp/a b"]]`) {
		t.Fatalf("json = %s", b)
	}
	plain := row{Text: r.Text, Runs: r.Runs}
	if r.equal(&plain) {
		t.Fatal("rows differing only in links compare equal")
	}
}

func TestMouseReporting(t *testing.T) {
	h := newHarness(t)
	spawnSh(t, h)
	// no mouse mode yet: clicks are dropped and frames say so
	h.send(map[string]any{"op": "text", "id": "1", "text": "printf '\\033[?1049h\\033[?1000h\\033[?1006h'; cat -v\r"})
	h.until("mouse mode", func(ev map[string]any) bool {
		return ev["ev"] == "frame" && ev["alt"] == true && ev["mouse"] == true
	})
	h.send(map[string]any{"op": "mouse", "id": "1", "x": 2, "y": 1, "button": "left"})
	h.untilScreen("^[[<0;3;2M^[[<0;3;2m")
	// the wheel becomes wheel events at the last click
	h.send(map[string]any{"op": "wheel", "id": "1", "delta": -1})
	h.untilScreen("^[[<65;3;2M")
	h.send(map[string]any{"op": "key", "id": "1", "key": "c", "mods": []string{"ctrl"}})
	h.send(map[string]any{"op": "text", "id": "1", "text": "printf '\\033[?1000l\\033[?1049l'\r"})
	h.until("mouse off", func(ev map[string]any) bool {
		return ev["ev"] == "frame" && ev["alt"] == false && ev["mouse"] == nil
	})
	h.send(map[string]any{"op": "kill", "id": "1"})
	h.until("exit", func(ev map[string]any) bool { return ev["ev"] == "exit" })
}

func TestParseNotify(t *testing.T) {
	for _, tc := range []struct {
		in, title, body string
		ok              bool
	}{
		{"9;Build finished", "", "Build finished", true},
		{"9;\n\nClaude is waiting for your input", "", "Claude is waiting for your input", true},
		{"9;3 tests failed", "", "3 tests failed", true},
		{"9;4;1;50", "", "", false}, // ConEmu progress
		{"9;4", "", "", false},
		{"9;", "", "", false},
		{"777;notify;Codex;Turn complete", "Codex", "Turn complete", true},
		{"777;notify;Only title", "Only title", "", true},
		{"777;notify;a;b;c", "a", "b;c", true},
		{"777;preexec", "", "", false},
		{"8;;http://x", "", "", false},
	} {
		title, body, ok := parseNotify([]byte(tc.in))
		if title != tc.title || body != tc.body || ok != tc.ok {
			t.Errorf("parseNotify(%q) = %q, %q, %v; want %q, %q, %v", tc.in, title, body, ok, tc.title, tc.body, tc.ok)
		}
	}
	long := strings.Repeat("é", 600)
	if _, body, _ := parseNotify([]byte("9;" + long)); len([]rune(body)) != 501 {
		t.Errorf("long body not clipped: %d runes", len([]rune(body)))
	}
}

const tinyPNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="

func TestParseImage(t *testing.T) {
	img, ok := parseImage([]byte("1337;File=name=eA==;inline=1;width=10:" + tinyPNG))
	if !ok || img.width != 1 || img.height != 1 || img.args["width"] != "10" {
		t.Fatalf("parseImage = %+v, %v", img, ok)
	}
	for _, bad := range []string{
		"1337;File=inline=0:" + tinyPNG, // a download, not a picture
		"1337;File=inline=1:!!!",        // not base64
		"1337;File=inline=1:aGVsbG8=",   // not an image
		"1337;SetUserVar=a=b",           // another 1337 command
	} {
		if _, ok := parseImage([]byte(bad)); ok {
			t.Errorf("parseImage(%q) accepted", bad)
		}
	}
}

func TestMultipartImage(t *testing.T) {
	var m *multipartImage
	half := len(tinyPNG) / 2
	for _, part := range []string{
		"1337;MultipartFile=inline=1;size=70",
		"1337;FilePart=" + tinyPNG[:half],
		"1337;FilePart=" + tinyPNG[half:],
	} {
		if _, ok := imageCommand(&m, []byte(part)); ok {
			t.Fatalf("%q finished an image early", part)
		}
	}
	img, ok := imageCommand(&m, []byte("1337;FileEnd"))
	if !ok || img.width != 1 || img.height != 1 {
		t.Fatalf("FileEnd = %+v, %v", img, ok)
	}
	if _, ok := imageCommand(&m, []byte("1337;FileEnd")); ok {
		t.Fatal("a second FileEnd produced another image")
	}
}

func TestInlineImageEvent(t *testing.T) {
	h := newHarness(t)
	spawnSh(t, h)
	h.send(map[string]any{"op": "text", "id": "1", "text": "printf '\\033]1337;File=inline=1:" + tinyPNG + "\\007\\n'\r"})
	ev := h.until("image", func(ev map[string]any) bool { return ev["ev"] == "image" })
	if ev["w"] != float64(1) || ev["h"] != float64(1) || ev["iid"] != float64(1) {
		t.Fatalf("image event = %v", ev)
	}
	frame := h.until("placement", func(ev map[string]any) bool { return ev["ev"] == "frame" && ev["img"] != nil })
	if placed, _ := frame["img"].([]any); len(placed) != 1 {
		t.Fatalf("frame img = %v", frame["img"])
	}
}

func TestNotifyAndFocus(t *testing.T) {
	h := newHarness(t)
	spawnSh(t, h)
	h.send(map[string]any{"op": "text", "id": "1", "text": "printf '\\033]9;4;1;50\\007\\033]9;turn done\\007\\033]777;notify;Agent;needs input\\007'\r"})
	first := h.until("OSC 9", func(ev map[string]any) bool { return ev["ev"] == "notify" })
	if first["body"] != "turn done" || first["title"] != nil && first["title"] != "" {
		t.Fatalf("OSC 9 event = %v (the progress sequence must not notify)", first)
	}
	second := h.until("OSC 777", func(ev map[string]any) bool { return ev["ev"] == "notify" })
	if second["title"] != "Agent" || second["body"] != "needs input" {
		t.Fatalf("OSC 777 event = %v", second)
	}
	// focus events reach the program only after it turns mode 1004 on
	h.send(map[string]any{"op": "focus", "id": "1", "focused": true})
	h.send(map[string]any{"op": "text", "id": "1", "text": "printf '\\033[?1004h'; cat -v\r"})
	h.untilScreen("cat -v")
	time.Sleep(100 * time.Millisecond)
	h.send(map[string]any{"op": "focus", "id": "1", "focused": false})
	h.send(map[string]any{"op": "focus", "id": "1", "focused": true})
	h.untilScreen("^[[O^[[I")
	h.send(map[string]any{"op": "kill", "id": "1"})
	h.until("exit", func(ev map[string]any) bool { return ev["ev"] == "exit" })
}

// emulatorOutput collects what an emulator sends to its program.
func emulatorOutput(em *vt.Emulator) func() string {
	ch := make(chan string, 64)
	go func() {
		buf := make([]byte, 256)
		for {
			n, err := em.Read(buf)
			if n > 0 {
				ch <- string(buf[:n])
			}
			if err != nil {
				return
			}
		}
	}()
	return func() string {
		var sb strings.Builder
		for {
			select {
			case s := <-ch:
				sb.WriteString(s)
			case <-time.After(50 * time.Millisecond):
				return sb.String()
			}
		}
	}
}

func TestEmulatorMouseModes(t *testing.T) {
	em := vt.NewEmulator(10, 5)
	read := emulatorOutput(em)
	click := uv.Mouse{X: 1, Y: 2, Button: uv.MouseLeft}
	if em.MouseTracking() {
		t.Fatal("mouse tracking on by default")
	}
	em.SendMouse(uv.MouseClickEvent(click))
	if got := read(); got != "" {
		t.Fatalf("click without mouse mode sent %q", got)
	}

	// X10: presses only, in the legacy encoding
	em.WriteString("\x1b[?9h")
	if !em.MouseTracking() {
		t.Fatal("X10 mode not reported")
	}
	em.SendMouse(uv.MouseClickEvent(click))
	em.SendMouse(uv.MouseReleaseEvent(click))
	if got := read(); got != "\x1b[M"+string(rune(32))+string(rune(32+2))+string(rune(32+3)) {
		t.Fatalf("X10 click = %q", got)
	}

	// normal tracking with SGR encoding: press and release
	em.WriteString("\x1b[?9l\x1b[?1000h\x1b[?1006h")
	em.SendMouse(uv.MouseClickEvent(click))
	em.SendMouse(uv.MouseReleaseEvent(click))
	if got := read(); got != "\x1b[<0;2;3M\x1b[<0;2;3m" {
		t.Fatalf("SGR click = %q", got)
	}
	em.WriteString("\x1b[?1000l")
	if em.MouseTracking() {
		t.Fatal("mouse tracking still on after reset")
	}
}

func TestWheelWithoutClickUsesCentre(t *testing.T) {
	h := newHarness(t)
	spawnSh(t, h)
	h.send(map[string]any{"op": "text", "id": "1", "text": "printf '\\033[?1049h\\033[?1002h\\033[?1006h'; cat -v\r"})
	h.until("mouse mode", func(ev map[string]any) bool { return ev["ev"] == "frame" && ev["mouse"] == true })
	h.send(map[string]any{"op": "wheel", "id": "1", "delta": 1})
	h.untilScreen("^[[<64;31;6M") // 60x10 grid: column 30, row 5, 1-based
	// clicks outside the grid are clamped onto it; unknown buttons are left clicks
	h.send(map[string]any{"op": "mouse", "id": "1", "x": 500, "y": 500, "button": "?", "mods": []string{"ctrl"}})
	h.untilScreen("^[[<16;60;10M")
	h.send(map[string]any{"op": "mouse", "id": "1", "x": 0, "y": 0, "button": "right"})
	h.untilScreen("^[[<2;1;1M")
	h.send(map[string]any{"op": "kill", "id": "1"})
	h.until("exit", func(ev map[string]any) bool { return ev["ev"] == "exit" })
}

// TestWindowsConPTY runs a real cmd.exe through ConPTY (Windows CI only).
func TestWindowsConPTY(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("Windows only")
	}
	h := newHarness(t)
	h.until("hello", func(ev map[string]any) bool { return ev["ev"] == "hello" })
	h.send(map[string]any{"op": "spawn", "id": "w", "cmd": []string{"cmd.exe"}, "cols": 80, "rows": 12})
	h.untilScreen(">")
	h.send(map[string]any{"op": "text", "id": "w", "text": "echo marker-%OS%\r"})
	h.untilScreen("marker-Windows_NT")
	h.send(map[string]any{"op": "resize", "id": "w", "cols": 60, "rows": 8})
	h.until("resized frame", func(ev map[string]any) bool { return ev["ev"] == "frame" && ev["n"].(float64) == 8 })
	h.send(map[string]any{"op": "text", "id": "w", "text": "exit 3\r"})
	ev := h.until("exit", func(ev map[string]any) bool { return ev["ev"] == "exit" })
	if ev["code"].(float64) != 3 {
		t.Fatalf("exit code = %v", ev["code"])
	}
}

func TestProtocolErrors(t *testing.T) {
	h := newHarness(t)
	h.until("hello", func(ev map[string]any) bool { return ev["ev"] == "hello" })
	isError := func(substr string) func(map[string]any) bool {
		return func(ev map[string]any) bool {
			return ev["ev"] == "error" && strings.Contains(ev["msg"].(string), substr)
		}
	}
	h.in.Write([]byte("{not json\n"))
	h.until("bad request", isError("bad request"))
	h.send(map[string]any{"op": "spawn", "id": "a"})
	h.until("spawn without cmd", isError("needs id and cmd"))
	h.send(map[string]any{"op": "text", "id": "ghost", "text": "x"})
	h.until("unknown session", isError("no such session"))
	if _, err := exec.LookPath("sh"); err != nil || runtime.GOOS == "windows" {
		return
	}
	h.send(map[string]any{"op": "spawn", "id": "a", "cmd": []string{"sh"}, "env": map[string]string{"PS1": "$ "}})
	h.send(map[string]any{"op": "spawn", "id": "a", "cmd": []string{"sh"}})
	h.until("duplicate id", isError("already exists"))
	h.send(map[string]any{"op": "frobnicate", "id": "a"})
	h.until("unknown op", isError(`unknown op "frobnicate"`))
	h.send(map[string]any{"op": "kill", "id": "a"})
	h.until("exit", func(ev map[string]any) bool { return ev["ev"] == "exit" })
}

func TestPasteAndCwd(t *testing.T) {
	h := newHarness(t)
	spawnSh(t, h)
	// a plain paste arrives as typed text, with line breaks as CR
	h.send(map[string]any{"op": "paste", "id": "1", "text": ""})
	h.send(map[string]any{"op": "paste", "id": "1", "text": "echo one\r\necho two\n"})
	h.until("both pasted lines", func(map[string]any) bool {
		return strings.Contains(h.screen(), "\none\n") && strings.Contains(h.screen(), "\ntwo\n")
	})
	// bracketed when the program asks for it
	h.send(map[string]any{"op": "text", "id": "1", "text": "printf '\\033[?2004hre''ady\\n'; cat -v\r"})
	h.untilScreen("\nready\n") // bracketed paste mode is on
	h.send(map[string]any{"op": "paste", "id": "1", "text": "a\nb"})
	h.send(map[string]any{"op": "key", "id": "1", "key": "enter"})
	h.until("bracketed paste", func(map[string]any) bool {
		// the tty echo and cat's copy may interleave: look for the markers
		scr := h.screen()
		return strings.Contains(scr, "^[[200~a") && strings.Contains(scr, "b^[[201~")
	})
	h.send(map[string]any{"op": "key", "id": "1", "key": "c", "mods": []string{"ctrl"}})
	h.send(map[string]any{"op": "text", "id": "1", "text": "printf '\\033[?2004l'\r"})

	if runtime.GOOS == "linux" || runtime.GOOS == "darwin" {
		dir := t.TempDir()
		h.send(map[string]any{"op": "text", "id": "1", "text": "cd '" + dir + "'\r"})
		h.until("cwd", func(ev map[string]any) bool {
			if ev["ev"] != "cwd" || ev["asked"] != true {
				h.send(map[string]any{"op": "cwd", "id": "1"})
				time.Sleep(20 * time.Millisecond)
				return false
			}
			got := ev["cwd"].(string)
			// macOS reports /private/var/... for /var/...
			return got == dir || strings.HasSuffix(got, dir)
		})
	}
	h.send(map[string]any{"op": "kill", "id": "1"})
	h.until("exit", func(ev map[string]any) bool { return ev["ev"] == "exit" })
}

// When the plugin goes away (stdin closes) every program is killed.
func TestShutdownKillsSessions(t *testing.T) {
	sh := needShell(t)
	h := newHarness(t)
	h.until("hello", func(ev map[string]any) bool { return ev["ev"] == "hello" })
	dir := t.TempDir()
	for _, id := range []string{"1", "2"} {
		h.send(map[string]any{"op": "spawn", "id": id, "cmd": []string{
			sh, "-c", "echo $$ > " + dir + "/" + id + "; exec sleep 30"}})
	}
	var pids []int
	for _, id := range []string{"1", "2"} {
		deadline := time.Now().Add(10 * time.Second)
		for {
			b, err := os.ReadFile(dir + "/" + id)
			if pid, perr := strconv.Atoi(strings.TrimSpace(string(b))); err == nil && perr == nil {
				pids = append(pids, pid)
				break
			}
			if time.Now().After(deadline) {
				t.Fatalf("session %s did not start", id)
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	h.in.Close()
	for range h.events { // the event stream ends once serve returns
	}
	for _, pid := range pids {
		deadline := time.Now().Add(5 * time.Second)
		for alive(pid) {
			if time.Now().After(deadline) {
				t.Fatalf("pid %d still running after shutdown", pid)
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
}

func alive(pid int) bool {
	p, err := os.FindProcess(pid)
	if err != nil {
		return false
	}
	// a killed child stays a zombie until reaped: treat that as gone
	out, _ := exec.Command("ps", "-o", "stat=", "-p", strconv.Itoa(pid)).Output()
	st := strings.TrimSpace(string(out))
	return p.Signal(syscall.Signal(0)) == nil && st != "" && !strings.HasPrefix(st, "Z")
}
