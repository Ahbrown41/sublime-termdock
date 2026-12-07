"""Tests for the Sublime-independent parts of the plugin.

The client test runs the real sidecar if it has been built (make build).
"""

import os
import json
import queue
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from termdock_lib import agents, links, styles  # noqa: E402
from termdock_lib.client import Screen, Sidecar  # noqa: E402


class AgentsTest(unittest.TestCase):
    def test_setup_copilot_merges_and_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".copilot", "settings.json")
            _, changed = agents.setup_copilot(path)           # creates the file
            self.assertEqual(changed, agents.COPILOT_SETTINGS)
            with open(path) as handle:
                data = json.load(handle)
            data.update({"model": "x", "beep": False})
            with open(path, "w") as handle:
                json.dump(data, handle)
            _, changed = agents.setup_copilot(path)
            self.assertEqual(changed, {"beep": True})
            with open(path) as handle:
                merged = json.load(handle)
            self.assertEqual(merged["model"], "x")            # other keys kept
            self.assertTrue(os.path.exists(path + ".termdock-backup"))
            self.assertEqual(agents.setup_copilot(path)[1], {})  # idempotent

    def test_setup_codex_edits_tui_table_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.toml")
            with open(path, "w") as handle:
                handle.write('model = "x"\n\n[tui]\nnotifications = false\n\n[other]\nnotification_method = "keep"\n')
            _, changed = agents.setup_codex(path)
            self.assertEqual(set(changed), {"notifications", "notification_method"})
            with open(path) as handle:
                text = handle.read()
            self.assertIn('[tui]\nnotifications = true\nnotification_method = "osc9"\n', text)
            self.assertIn('[other]\nnotification_method = "keep"', text)
            self.assertEqual(agents.setup_codex(path)[1], {})
            fresh = os.path.join(tmp, "new", "config.toml")
            agents.setup_codex(fresh)
            with open(fresh) as handle:
                self.assertEqual(handle.read(), '[tui]\nnotifications = true\nnotification_method = "osc9"\n')

    def test_setup_claude_sets_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            self.assertEqual(agents.setup_claude(path)[1], agents.CLAUDE_SETTINGS)

    def test_setup_copilot_refuses_commented_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            with open(path, "w") as handle:
                handle.write('// mine\n{"model": "x"}\n')
            with self.assertRaises(ValueError):
                agents.setup_copilot(path)
            with open(path) as handle:
                self.assertIn("// mine", handle.read())


class StylesTest(unittest.TestCase):
    def setUp(self):
        self.palette = styles.palette_from_theme({"background": "#000000", "foreground": "#ffffff"})

    def test_parse_color(self):
        self.assertEqual(styles.parse_color("#0a0B0c"), (10, 11, 12))
        self.assertEqual(styles.parse_color("#0a0b0cff"), (10, 11, 12))
        self.assertEqual(styles.parse_color("#abc"), (170, 187, 204))
        self.assertEqual(styles.parse_color("rgb(1, 2, 3)"), (1, 2, 3))
        self.assertEqual(styles.parse_color("rgba(1, 2, 3, 0.5)"), (1, 2, 3))
        self.assertIsNone(styles.parse_color("nope"))

    def test_plain_runs_need_no_region(self):
        self.assertIsNone(styles.resolve("", "", 0, self.palette))
        # explicit colours equal to the defaults are plain too
        self.assertIsNone(styles.resolve("#ffffff", "#000000", 0, self.palette))

    def test_ansi_bold_reverse_faint(self):
        red = self.palette.ansi[1]
        st = styles.resolve("1", "", 0, self.palette)
        self.assertEqual((st.fg, st.bg), (red, (0, 0, 0)))
        st = styles.resolve("1", "", styles.ATTR_BOLD, self.palette)
        self.assertEqual(st.fg, self.palette.ansi[9])
        self.assertTrue(st.bold)
        st = styles.resolve("1", "", styles.ATTR_BOLD, self.palette, bold_as_bright=False)
        self.assertEqual(st.fg, red)
        st = styles.resolve("", "", styles.ATTR_REVERSE, self.palette)
        self.assertEqual((st.fg, st.bg), ((0, 0, 0), (255, 255, 255)))
        st = styles.resolve("", "", styles.ATTR_FAINT, self.palette)
        self.assertTrue(0 < st.fg[0] < 255)
        st = styles.resolve("", "", styles.ATTR_UNDERLINE, self.palette)
        self.assertTrue(st.underline)

    def test_scheme_never_matches_global_background(self):
        st = styles.resolve("1", "", 0, self.palette)
        inv = styles.resolve("", "#102030", 0, self.palette)
        doc = styles.scheme("t", self.palette, [st, inv])
        self.assertEqual(doc["globals"]["background"], "#000000")
        rules = {r["scope"]: r for r in doc["rules"]}
        self.assertEqual(rules[st.scope()]["background"], "#000001")
        self.assertEqual(rules[inv.scope()]["background"], "#102030")
        self.assertNotEqual(st.scope(), inv.scope())

    def test_panel_tint_replaces_background(self):
        palette = styles.palette_from_style({"background": "#2d2a2e"})
        styles.apply_tint(palette, "#3a3d4b")
        self.assertEqual(palette.background, (0x3a, 0x3d, 0x4b))
        styles.apply_tint(palette, None)
        self.assertEqual(palette.background, (0x3a, 0x3d, 0x4b))
        half = styles.palette_from_style({"background": "#000000"})
        styles.apply_tint(half, "#ffffff80")
        self.assertEqual(half.background, (128, 128, 128))

    def test_scheme_canvas_matches_default_run_background(self):
        for background in ("#273136", "#ffffff"):
            with self.subTest(background=background):
                palette = styles.palette_from_theme({"background": background})
                run = styles.resolve("1", "", 0, palette)
                doc = styles.scheme("t", palette, [run])
                rules = {rule["scope"]: rule for rule in doc["rules"]}
                canvas = rules[styles.BACKGROUND_SCOPE]
                self.assertEqual(canvas["background"], rules[run.scope()]["background"])
                self.assertEqual(canvas["foreground"], doc["globals"]["foreground"])
                self.assertNotEqual(canvas["background"], doc["globals"]["background"])

    def test_auto_palette_follows_scheme(self):
        style = {
            "background": "#272822", "foreground": "#f8f8f2", "caret": "#f8f8f0",
            "selection": "#49483e", "redish": "#f92672", "greenish": "#a6e22e",
            "yellowish": "#e6db74", "bluish": "#66d9ef", "purplish": "#ae81ff",
        }
        p = styles.palette_from_style(style)
        self.assertEqual(p.background, (0x27, 0x28, 0x22))
        self.assertEqual(p.caret, (0xf8, 0xf8, 0xf0))
        self.assertEqual(p.ansi[1], (0xf9, 0x26, 0x72))
        self.assertEqual(p.ansi[2], (0xa6, 0xe2, 0x2e))
        self.assertEqual(p.ansi[15], p.foreground)
        # no cyanish in this scheme: falls back to a default, never crashes
        self.assertEqual(len(p.ansi), 16)
        # a light scheme gets dark "black" text
        light = styles.palette_from_style({"background": "#ffffff", "foreground": "#222222"})
        self.assertLess(styles.luminance(light.ansi[0]), 0.3)
        # and an empty style still yields a usable palette
        self.assertEqual(len(styles.palette_from_style({}).ansi), 16)


    def test_overrides(self):
        p = styles.palette_from_style({"background": "#000000", "foreground": "#ffffff"})
        blue = p.ansi[4]
        styles.apply_overrides(p, {"background": "#101014", "caret": "nope",
                                   "ansi": {"1": "#ff0000", "99": "#ffffff", "x": "#fff"}})
        self.assertEqual(p.background, (0x10, 0x10, 0x14))
        self.assertEqual(p.caret, (255, 255, 255))  # bad colour ignored
        self.assertEqual(p.ansi[1], (255, 0, 0))
        self.assertEqual(p.ansi[4], blue)
        styles.apply_overrides(p, {"ansi": [None, None, "#00ff00"]})
        self.assertEqual((p.ansi[1], p.ansi[2]), ((255, 0, 0), (0, 255, 0)))
        styles.apply_overrides(p, None)


class LinksTest(unittest.TestCase):
    def test_target_at(self):
        line = 'see https://example.com/a?b=1). then ./src/main.go:42:7: error, and plain.txt'
        self.assertEqual(links.target_at(line, 6), ("url", "https://example.com/a?b=1"))
        self.assertEqual(links.target_at(line, line.index("main.go")), ("file", "./src/main.go", 42, 7))
        self.assertEqual(links.target_at(line, line.index("42")), ("file", "./src/main.go", 42, 7))
        self.assertEqual(links.target_at(line, line.index("plain")), ("file", "plain.txt", 0, 0))
        self.assertEqual(links.target_at(line, line.index("error")), ("file", "error", 0, 0))
        self.assertIsNone(links.target_at(line, 3))                    # the space after "see"
        self.assertIsNone(links.target_at("a -- b", 2))
        self.assertIsNone(links.target_at("", 0))
        frame = '  File "app/run.py", line 12, in main'
        self.assertEqual(links.target_at(frame, 10), ("file", "app/run.py", 12, 0))
        self.assertEqual(links.target_at(frame, frame.index("12")), ("file", "app/run.py", 12, 0))
        self.assertEqual(links.target_at("~/notes.md:3", 4), ("file", "~/notes.md", 3, 0))
        self.assertEqual(links.target_at("end of sentence file.py.", 18), ("file", "file.py", 0, 0))
        # long junk must not hang the path matcher
        self.assertIsNotNone(links.target_at("a/" * 5000 + "!", 10))

    def test_cwd_and_resolve(self):
        self.assertEqual(links.cwd_path("file://host/Users/me/My%20Code"), "/Users/me/My Code")
        self.assertEqual(links.cwd_path("/tmp/x"), "/tmp/x")
        self.assertEqual(links.cwd_path(None), "")
        here = os.path.dirname(os.path.abspath(__file__))
        name = os.path.basename(__file__)
        self.assertEqual(links.resolve(name, ["", "/nonexistent", here]), os.path.join(here, name))
        self.assertEqual(links.resolve(os.path.join(here, name), []), os.path.join(here, name))
        self.assertIsNone(links.resolve("nope.txt", [here]))
        self.assertIsNone(links.resolve(here, []))   # a directory is not a file


class QuotedPathTest(unittest.TestCase):
    def test_quoted_paths_with_spaces(self):
        line = 'error in "my dir/app.py":12:3 here'
        for col in (line.index('"'), line.index("dir"), line.index("12"), line.index(":3") + 1):
            self.assertEqual(links.target_at(line, col), ("file", "my dir/app.py", 12, 3), col)
        self.assertEqual(links.target_at("open 'notes v2.txt' now", 8), ("file", "notes v2.txt", 0, 0))
        self.assertEqual(links.target_at('cp "C:\\Program Files\\x.exe"', 6),
                         ("file", "C:\\Program Files\\x.exe", 0, 0))
        # outside the quotes, the ordinary matcher applies
        self.assertEqual(links.target_at('"a b.txt" and c.py', 15), ("file", "c.py", 0, 0))
        # quoted prose is not a path: the word under the pointer is tried instead
        self.assertEqual(links.target_at('say "hello world" ok', 6), ("file", "hello", 0, 0))
        self.assertEqual(links.target_at('say "v. 2 is out" ok', 8), ("file", "2", 0, 0))
        # URLs win over quotes
        self.assertEqual(links.target_at('"https://x.org/a b"', 3), ("url", "https://x.org/a"))

    def test_file_url_path(self):
        self.assertEqual(links.file_url_path("file:///tmp/a%20b.txt"), "/tmp/a b.txt")
        self.assertEqual(links.file_url_path("file://myhost/tmp/x"), "/tmp/x")
        self.assertIsNone(links.file_url_path("https://example.com/"))
        self.assertIsNone(links.file_url_path("file://"))
        drive = links.file_url_path("file:///C:/Users/me/a.txt")
        self.assertEqual(drive, "C:/Users/me/a.txt" if os.name == "nt" else "/C:/Users/me/a.txt")


class ScreenTest(unittest.TestCase):
    def test_links_and_mouse(self):
        s = Screen(max_history=100)
        s.apply({"n": 2, "rows": [{"y": 1, "t": "go here", "l": [[3, 4, "https://a"]]}], "mouse": True})
        self.assertTrue(s.mouse)
        self.assertEqual(s.row_link(1, 3), "https://a")
        self.assertEqual(s.row_link(1, 6), "https://a")
        self.assertIsNone(s.row_link(1, 7))
        self.assertIsNone(s.row_link(1, 2))
        self.assertIsNone(s.row_link(0, 3))
        self.assertIsNone(s.row_link(5, 0))
        # a row redrawn without links loses them; the mouse flag follows each frame
        s.apply({"n": 2, "rows": [{"y": 1, "t": "plain"}]})
        self.assertIsNone(s.row_link(1, 3))
        self.assertFalse(s.mouse)
        # shrinking the grid drops the links of removed rows
        s.apply({"n": 3, "rows": [{"y": 2, "t": "x", "l": [[0, 1, "u"]]}]})
        s.apply({"n": 2, "rows": []})
        self.assertEqual(len(s.row_links), 2)

        # history keeps links by absolute line number
        hist = [{"t": "h%d" % i} for i in range(50)]
        hist[10]["l"] = [[0, 2, "file:///ten"]]
        s.apply({"n": 2, "hist": hist})
        self.assertEqual(s.history_link(10, 1), "file:///ten")
        self.assertIsNone(s.history_link(10, 2))
        self.assertIsNone(s.history_link(11, 0))
        # trimming moves the index with history_base and forgets old links
        s.apply({"n": 2, "hist": [{"t": "y"}] * 119 + [{"t": "x", "l": [[0, 1, "late"]]}]})
        self.assertEqual(s.history_base, 70)      # 170 lines, capped at 100
        self.assertEqual(list(s.history_links), [169])
        self.assertEqual(s.history_link(99, 0), "late")
        self.assertIsNone(s.history_link(10, 1))  # now a different line
        # a reset forgets every history link
        s.apply({"n": 2, "reset": True, "hist": [{"t": "fresh"}]})
        self.assertEqual(s.history_links, {})

    def test_rows_and_cursor(self):
        s = Screen()
        delta = s.apply({"n": 3, "rows": [{"y": 0, "t": "a"}, {"y": 2, "t": "c", "r": [[0, 1, "1", "", 0]]}],
                         "cur": {"x": 1, "y": 0, "vis": True}})
        self.assertIsNone(delta.rows)  # first frame sizes the grid: redraw all rows
        self.assertEqual([t for t, _ in s.rows], ["a", "", "c"])
        self.assertEqual(s.cursor, (1, 0))
        delta = s.apply({"n": 3, "rows": [{"y": 1, "t": "b"}], "cur": {"vis": False}, "alt": True})
        self.assertEqual(delta.rows, [1])
        self.assertIsNone(s.cursor)
        self.assertTrue(s.alt)
        self.assertIsNone(s.apply({"n": 2, "rows": []}).rows)
        self.assertEqual(len(s.rows), 2)

    def test_history(self):
        s = Screen(max_history=100)
        delta = s.apply({"n": 1, "hist": [{"t": "h%d" % i, "r": [[0, 1, "1", "", 0]]} for i in range(50)]})
        self.assertEqual((len(delta.history), delta.trimmed, delta.reset), (50, 0, False))
        self.assertEqual(s.history[0], ("h0", [[0, 1, "1", "", 0]]))
        # within the slack nothing is trimmed, so the view is not edited at both ends
        delta = s.apply({"n": 1, "hist": [{"t": "h%d" % i} for i in range(50, 160)]})
        self.assertEqual((delta.trimmed, len(s.history), s.history_base), (0, 160, 0))
        # past it, the oldest lines go in one chunk
        delta = s.apply({"n": 1, "hist": [{"t": "h%d" % i} for i in range(160, 170)]})
        self.assertEqual((delta.trimmed, delta.reset, len(s.history), s.history_base), (70, False, 100, 70))
        self.assertEqual(s.history[0][0], "h70")
        # a flood bigger than everything held is a reset, not a patch
        delta = s.apply({"n": 1, "hist": [{"t": "x%d" % i} for i in range(500)]})
        self.assertTrue(delta.reset)
        self.assertEqual((len(s.history), s.history_base, s.history[-1][0]), (100, 570, "x499"))
        # the sidecar clearing its scrollback empties ours; indexes keep growing
        delta = s.apply({"n": 1, "reset": True, "hist": [{"t": "new"}]})
        self.assertTrue(delta.reset)
        self.assertEqual((list(s.history), s.history_base), ([("new", [])], 670))


def _sidecar_binary():
    exe = ".exe" if os.name == "nt" else ""
    path = os.path.join(ROOT, "bin", "termdockd" + exe)
    return path if os.path.isfile(path) else None


@unittest.skipUnless(_sidecar_binary() and os.name != "nt", "sidecar not built (make build)")
class SidecarTest(unittest.TestCase):
    def test_round_trip(self):
        events = queue.Queue()
        proc = Sidecar(_sidecar_binary(), events.put, lambda: events.put({"ev": "gone"}))
        proc.start()
        screen = Screen()

        def wait(pred):
            while True:
                ev = events.get(timeout=10)
                if ev.get("ev") == "frame":
                    screen.apply(ev)
                if pred(ev):
                    return ev

        try:
            wait(lambda ev: ev.get("ev") == "hello")
            self.assertTrue(proc.send(op="spawn", id="a", cmd=["sh"], cols=40, rows=6, env={"PS1": "$ "}))
            # wait for the prompt: text typed earlier is echoed ahead of it
            wait(lambda ev: any(t.startswith("$") for t, _ in screen.rows))
            proc.send(op="text", id="a", text="printf '\\033[32mgreen\\033[0m ünï\\n'\r")
            wait(lambda ev: any(t.startswith("green ünï") for t, _ in screen.rows))
            row = [r for r in screen.rows if r[0].startswith("green")][0]
            self.assertEqual(row[1], [[0, 5, "2", "", 0]])
            # OSC 8 hyperlinks arrive as link spans; mouse mode as a flag
            proc.send(op="text", id="a",
                      text="printf '\\033]8;;https://x.org/?a=1;b=2\\033\\\\link\\033]8;;\\033\\\\ end\\n'\r")
            wait(lambda ev: any(t.startswith("link end") for t, _ in screen.rows))
            y = [i for i, (t, _) in enumerate(screen.rows) if t.startswith("link end")][0]
            self.assertEqual(screen.row_links[y], [[0, 4, "https://x.org/?a=1;b=2"]])
            self.assertFalse(screen.mouse)
            proc.send(op="text", id="a", text="printf '\\033[?1000h'\r")
            wait(lambda ev: screen.mouse)
            proc.send(op="kill", id="a")
            wait(lambda ev: ev.get("ev") == "exit")
        finally:
            proc.stop()
        wait(lambda ev: ev.get("ev") == "gone")
        self.assertFalse(proc.send(op="text", id="a", text="x"))


if __name__ == "__main__":
    unittest.main()
