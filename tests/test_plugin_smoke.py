"""Smoke test: drive termdock.py against a minimal fake of the Sublime API and
the real sidecar. This catches plumbing errors (wrong arguments, bad offsets);
it cannot prove how Sublime itself draws things.
"""

import importlib
import os
import queue
import sys
import tempfile
import time
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BINARY = os.path.join(ROOT, "bin", "termdockd")

_timeouts = queue.Queue()
_tmp = os.path.realpath(tempfile.mkdtemp())


class Region(object):
    def __init__(self, a, b=None):
        self.a, self.b = a, a if b is None else b

    def empty(self):
        return self.a == self.b

    def begin(self):
        return min(self.a, self.b)

    def end(self):
        return max(self.a, self.b)


class Settings(dict):
    def set(self, key, value):
        self[key] = value

    def erase(self, key):
        self.pop(key, None)

    def add_on_change(self, key, fn):
        pass

    def clear_on_change(self, key):
        pass


class Selection(list):
    def add(self, region):
        self.append(region)


class View(object):
    _next = 1

    def __init__(self, window):
        self._id, View._next = View._next, View._next + 1
        self._window = window
        self._settings = Settings()
        self.text = ""
        self.regions = {}
        self.read_only = False
        self._sel = Selection()
        self._viewport = (0.0, 0.0)
        self.phantom_sets = []
        self.commands = None

    def id(self):
        return self._id

    def window(self):
        return self._window

    def settings(self):
        return self._settings

    def set_read_only(self, flag):
        self.read_only = flag

    def sel(self):
        return self._sel

    def size(self):
        return len(self.text)

    def rowcol(self, point):
        before = self.text[:point]
        return (before.count("\n"), point - (before.rfind("\n") + 1))

    def text_point(self, row, col):
        point = 0
        for _ in range(row):
            nxt = self.text.find("\n", point)
            if nxt < 0:
                return len(self.text)
            point = nxt + 1
        return point + col

    def line(self, point):
        start = self.text.rfind("\n", 0, point) + 1
        end = self.text.find("\n", point)
        return Region(start, len(self.text) if end < 0 else end)

    def substr(self, region):
        return self.text[region.begin():region.end()]

    # Like Sublime, regions, phantoms and the selection move with edits. A
    # point exactly at an insertion is deliberately left where it is: the
    # plugin must not depend on which way Sublime resolves that case.
    def _tracked(self):
        for regions, _, _ in self.regions.values():
            for region in regions:
                yield region
        for region in self._sel:
            yield region
        for phantoms in self.phantom_sets:
            for phantom in phantoms.phantoms:
                yield phantom.region

    def _move(self, fn):
        for region in self._tracked():
            region.a, region.b = fn(region.a), fn(region.b)

    def insert(self, edit, point, text):
        assert not self.read_only
        self.text = self.text[:point] + text + self.text[point:]
        self._move(lambda e: e + len(text) if e > point else e)

    def erase(self, edit, region):
        assert not self.read_only
        a, b = region.begin(), region.end()
        self.text = self.text[:a] + self.text[b:]
        self._move(lambda e: e - (b - a) if e > b else (a if e > a else e))

    def replace(self, edit, region, text):
        self.erase(edit, region)
        self.insert(edit, region.begin(), text)

    def get_regions(self, key):
        return [Region(r.a, r.b) for r in self.regions.get(key, ([], "", 0))[0]]

    def text_to_layout(self, point):
        row, col = self.rowcol(point)
        return (col * 10.0, row * 20.0)

    def add_regions(self, key, regions, scope="", icon="", flags=0):
        self.regions[key] = (list(regions), scope, flags)

    def erase_regions(self, key):
        self.regions.pop(key, None)

    def viewport_position(self):
        return self._viewport

    def set_viewport_position(self, pos, animate=True):
        self._viewport = (float(pos[0]), float(pos[1]))

    def window_to_text(self, xy):
        return xy[0]   # the test passes a text point as "x"

    def viewport_extent(self):
        return (410.0, 180.0)   # 40 columns (after margin), 7 grid rows

    def em_width(self):
        return 10.0

    def line_height(self):
        return 20.0

    def style(self):
        return {"background": "#101010", "foreground": "#e0e0e0", "redish": "#ff0000", "greenish": "#00ff00"}

    def run_command(self, name, args=None):
        cls = "".join(p.title() for p in name.split("_")) + "Command"
        getattr(self.commands, cls)(self).run(object(), **(args or {}))


class Window(object):
    def __init__(self):
        self.panel = None
        self._active_panel = None
        self.commands = None
        self.focused = None

    def id(self):
        return 1

    def find_output_panel(self, name):
        return self.panel

    def create_output_panel(self, name):
        self.panel = View(self)
        self.panel.commands = self.commands
        return self.panel

    def active_panel(self):
        return self._active_panel

    def active_view(self):
        return None

    def views(self):
        return []

    def focus_view(self, view):
        self.focused = view

    def folders(self):
        return [_tmp]

    def open_file(self, name, flags=0):
        self.opened = name

    def show_quick_panel(self, items, on_select, *args):
        self.quick_panel = items

    def project_data(self):
        return {"settings": {"termdock": {"env": {"FROM_PROJECT": "proj"}}}}

    def extract_variables(self):
        return {"folder": _tmp}

    def run_command(self, name, args=None):
        if name == "show_panel":
            self._active_panel = args["panel"]
        elif name == "hide_panel":
            self._active_panel = None
        else:
            cls = "".join(p.title() for p in name.split("_")) + "Command"
            getattr(self.commands, cls)(self).run(**(args or {}))


class _Command(object):
    def __init__(self, target):
        self.view = self.window = target


def _install_fake_sublime():
    sublime = types.ModuleType("sublime")
    sublime.Region = Region
    sublime.LAYOUT_INLINE = 0
    sublime.ENCODED_POSITION = 1
    sublime.DRAW_NO_OUTLINE, sublime.DRAW_NO_FILL, sublime.DRAW_SOLID_UNDERLINE = 256, 32, 512
    sublime.platform = lambda: "linux"
    sublime.arch = lambda: "x64"
    sublime.packages_path = lambda: _tmp
    sublime.set_timeout = lambda fn, delay=0: _timeouts.put(fn)
    sublime.status_message = lambda msg: None
    sublime.error_message = lambda msg: (_ for _ in ()).throw(AssertionError(msg))
    sublime.expand_variables = lambda value, variables: value
    sublime.get_clipboard = lambda: "pasted"
    sublime.clipboard = []
    sublime.set_clipboard = sublime.clipboard.append
    sublime.ok_cancel_dialog = lambda msg, ok="": True
    sublime.save_settings = lambda name: None

    # Like Sublime, only report a new file as a resource a little after it
    # appears on disk (the index is asynchronous).
    seen = {}

    def find_resources(pattern):
        path = os.path.join(_tmp, "User", "TermDock", pattern)
        if not os.path.exists(path):
            return []
        seen[path] = seen.get(path, 0) + 1
        return ["Packages/User/TermDock/" + pattern] if seen[path] > 2 else []

    sublime.find_resources = find_resources
    conf = Settings({
        "profiles": [{"name": "sh", "cmd": ["sh"], "env": {"PS1": "$ "}}],
        "sidecar_path": BINARY,
        "theme": "auto",
        "close_on_exit": "success",
        "scrollback_lines": 100,
        "confirm_close": True,
        "env": {"FROM_SETTINGS": "glob"},
        "theme_overrides": {"ansi": {"1": "#ff0000"}},
        "passthrough_keys": ["ctrl+p"],
        "copy_on_select": True,
    })
    sublime.conf = conf
    sublime.load_settings = lambda name: conf

    class Phantom(object):
        def __init__(self, region, content, layout, on_navigate=None):
            self.region, self.content, self.on_navigate = region, content, on_navigate

    class PhantomSet(object):
        def __init__(self, view, key=""):
            self.phantoms = []
            view.phantom_sets.append(self)

        def update(self, phantoms):
            self.phantoms = list(phantoms)

    sublime.Phantom, sublime.PhantomSet = Phantom, PhantomSet
    plugin = types.ModuleType("sublime_plugin")
    plugin.TextCommand = plugin.WindowCommand = _Command
    plugin.EventListener = object
    sys.modules["sublime"], sys.modules["sublime_plugin"] = sublime, plugin


@unittest.skipUnless(os.path.isfile(BINARY) and os.name != "nt", "sidecar not built (make build)")
class PluginSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _install_fake_sublime()
        sys.path.insert(0, os.path.dirname(ROOT))
        cls.td = importlib.import_module(os.path.basename(ROOT) + ".termdock")
        cls.td.plugin_loaded()

    @classmethod
    def tearDownClass(cls):
        cls.td.plugin_unloaded()

    def pump(self, until, what):
        deadline = time.time() + 10
        while not until():
            if time.time() > deadline:
                self.fail("timeout waiting for %s; panel:\n%s" % (what, self.window.panel.text))
            try:
                _timeouts.get(timeout=0.05)()
            except queue.Empty:
                pass

    def test_dock(self):
        td = self.td
        window = self.window = Window()
        window.commands = td
        window.run_command("termdock_toggle")
        dock = td.dock_for(window)
        view = window.panel
        self.assertEqual(dock.size, (40, 7))
        self.assertTrue(view.read_only)
        # the scheme is only applied once Sublime has indexed the new file
        self.assertNotIn("color_scheme", view.settings())

        self.pump(lambda: "$" in view.text, "prompt")
        self.pump(lambda: view.settings().get("color_scheme") ==
                  "Packages/User/TermDock/auto.hidden-color-scheme", "colour scheme")
        # no history yet: the tab strip line, then the 7 screen rows
        self.assertEqual(view.text.split("\n")[0], " ")
        self.assertEqual(view.text.count("\n"), 7)

        def strip_point():
            return dock.phantoms.phantoms[0].region.a

        def strip_row():
            return view.rowcol(strip_point())[0]
        self.assertEqual(strip_row(), 0)
        tabs = dock.phantoms.phantoms[0].content
        self.assertIn(">sh</a>", tabs)

        for ch in "printf '\\033[31;4mred\\033[0m ok\\n'":
            view.run_command("termdock_text", {"character": ch})
        view.run_command("termdock_key", {"key": "enter"})
        self.pump(lambda: "\nred ok" in view.text, "output")

        # the red underlined run becomes a fill region and an underline region
        red = [k for k in view.regions if k.startswith("td:") and "fff0000" in k]
        self.assertEqual(len(red), 1, view.regions.keys())
        regions, scope, _ = view.regions[red[0]]
        self.assertEqual(view.substr(regions[0]), "red")
        self.assertIn("tdu:" + scope, view.regions)
        with open(dock.theme.file) as handle:
            self.assertIn(scope, handle.read())

        # caret sits on the terminal cursor (after the prompt on the last used row)
        self.pump(lambda: len(view.sel()) == 1 and view.substr(view.line(view.sel()[0].a)).startswith("$"), "cursor")

        # Output that scrolls off the screen becomes history above the tab
        # strip, in the same buffer, so Sublime can scroll it natively.
        for ch in "printf '\\033[32mgreen\\033[0m\\n'; seq 1 30":
            view.run_command("termdock_text", {"character": ch})
        view.run_command("termdock_key", {"key": "enter"})
        self.pump(lambda: "\n30\n" in view.text, "seq output")
        lines = view.text.split("\n")
        hist = dock.history_lines
        self.assertGreater(hist, 25)
        self.assertEqual(lines[hist], " ")                  # the strip line
        self.assertEqual(strip_row(), hist)                 # phantom moved with it
        self.assertEqual(len(lines), hist + 1 + 7)
        self.assertEqual(len(dock.active.screen.history), hist)
        joined = "\n".join(lines[:hist])
        self.assertIn("red ok\n", joined)
        self.assertIn("\n1\n2\n3\n", joined + "\n")
        # the view follows the live screen: tab strip at the top of the panel
        self.assertEqual(view.viewport_position(), (0.0, hist * 20.0))
        # history keeps its colours, as regions that moved with the text
        coloured = {}
        for key, (regions, scope, _) in view.regions.items():
            if key.startswith("tdh"):
                for region in regions:
                    coloured[view.substr(region)] = key
        self.assertIn("red", coloured)
        self.assertIn("green", coloured)
        self.assertTrue(any(k.startswith("tdh") and "u:" in k for k in view.regions))  # underline kept

        # the user scrolls up: new output must not pull the view back down
        view.set_viewport_position((0, 60.0))
        for ch in "echo more":
            view.run_command("termdock_text", {"character": ch})
        # ...typing jumps back to the live screen, like any terminal
        self.assertEqual(view.viewport_position(), (0.0, dock.history_lines * 20.0))
        view.set_viewport_position((0, 60.0))
        dock.note_viewport()
        self.assertFalse(dock.following)
        dock.active.send("key", key="enter")
        self.pump(lambda: "\nmore\n" in view.text, "output while scrolled back")
        self.assertEqual(view.viewport_position(), (0.0, 60.0))
        # keyboard scrolling, and coming to rest at the bottom re-attaches
        view.run_command("termdock_scroll", {"lines": 1})
        self.assertEqual(view.viewport_position(), (0.0, 40.0))
        view.run_command("termdock_scroll", {"to": "bottom"})
        self.assertTrue(dock.following)
        view.set_viewport_position((0, dock.history_lines * 20.0 - 5.0))
        dock.following = False
        dock.note_viewport(); dock.note_viewport(); dock.note_viewport()
        self.assertTrue(dock.following)
        self.assertEqual(view.viewport_position(), (0.0, dock.history_lines * 20.0))

        # full-screen programs get the wheel as arrow keys instead
        for ch in "printf '\\033[?1049h'; cat -v":
            view.run_command("termdock_text", {"character": ch})
        view.run_command("termdock_key", {"key": "enter"})
        self.pump(lambda: dock.active.screen.alt, "alt screen")
        view.set_viewport_position((0, dock.history_lines * 20.0 - 40.0))
        dock.note_viewport()
        self.pump(lambda: "^[[A^[[A" in view.text, "wheel as arrows")
        self.assertEqual(view.viewport_position(), (0.0, dock.history_lines * 20.0))
        view.run_command("termdock_key", {"key": "c", "mods": ["ctrl"]})
        self.pump(lambda: view.text.rstrip().endswith("$"), "prompt after cat")
        for ch in "printf '\\033[?1049l'":
            view.run_command("termdock_text", {"character": ch})
        view.run_command("termdock_key", {"key": "enter"})
        self.pump(lambda: not dock.active.screen.alt, "main screen")

        # cmd/ctrl+click on a path opens it relative to the shell's directory
        os.makedirs(os.path.join(_tmp, "sub"), exist_ok=True)
        with open(os.path.join(_tmp, "sub", "main.go"), "w") as handle:
            handle.write("package main\n")
        for ch in "cd sub; echo at main.go:12:5 ok":
            view.run_command("termdock_text", {"character": ch})
        view.run_command("termdock_key", {"key": "enter"})
        self.pump(lambda: "\nat main.go:12:5 ok" in view.text, "path output")
        point = view.text.index("\nat main.go:12:5 ok") + 6
        listener = td.TermdockListener()
        click = {"event": {"x": point, "y": 0}, "additive": True}
        self.assertEqual(listener.on_text_command(view, "drag_select", click), ("termdock_noop", {}))
        self.pump(lambda: getattr(window, "opened", None), "file opened")
        self.assertEqual(window.opened, os.path.join(os.path.realpath(_tmp), "sub", "main.go") + ":12:5")
        # a plain click, or a click on nothing, is left to Sublime
        self.assertIsNone(listener.on_text_command(view, "drag_select", {"event": {"x": point, "y": 0}}))
        blank = {"event": {"x": view.text.index("\nat main.go") + 3, "y": 0}, "additive": True}
        self.assertIsNone(listener.on_text_command(view, "drag_select", blank))
        for ch in "cd ..":
            view.run_command("termdock_text", {"character": ch})
        view.run_command("termdock_key", {"key": "enter"})

        # second tab, then switch back by clicking the first
        first = dock.active
        window.run_command("termdock_new", {"profile": "sh"})
        self.assertEqual(len(dock.sessions), 2)
        self.pump(lambda: "$" in view.text and "at main.go" not in view.text, "second tab")
        self.assertEqual(dock.history_lines, 0)             # the new tab has no history
        self.assertFalse(any(k.startswith("tdh") for k in view.regions))
        dock.on_tab_click("switch:" + first.id)
        self.assertIn("\nat main.go:12:5 ok", view.text)
        # switching back rebuilds the first tab's history, colours included
        self.assertEqual(dock.history_lines, len(first.screen.history))
        self.assertIn("\n1\n2\n3\n", view.text)
        self.assertIn("green", [view.substr(r) for k, (rs, _, _) in view.regions.items()
                                if k.startswith("tdh") for r in rs])
        self.assertEqual(view.text.split("\n")[strip_row()], " ")

        # options: project settings override the settings file; keys can be
        # handed back to Sublime; selecting copies
        for ch in "echo $FROM_PROJECT-$FROM_SETTINGS":
            view.run_command("termdock_text", {"character": ch})
        view.run_command("termdock_key", {"key": "enter"})
        self.pump(lambda: "\nproj-\n" in view.text + "\n", "project env override")
        listener = td.TermdockListener()
        self.assertFalse(listener.on_query_context(view, "termdock.sends", 0, "ctrl+p", False))
        self.assertTrue(listener.on_query_context(view, "termdock.sends", 0, "ctrl+c", False))
        self.assertIsNone(listener.on_query_context(view, "other", 0, "x", False))
        start = view.text.index("\nat main.go") + 4
        view.sel().clear()
        view.sel().add(Region(start, start + 4))
        listener.on_selection_modified_async(view)
        self.assertEqual(sys.modules["sublime"].clipboard, ["main"])
        view.sel().clear()

        # a failing program keeps its tab (close_on_exit: "success")
        for ch in "exit 7":
            view.run_command("termdock_text", {"character": ch})
        view.run_command("termdock_key", {"key": "enter"})
        self.pump(lambda: first.exited, "kept tab")
        self.assertIn("sh (exited)", dock.phantoms.phantoms[0].content)
        self.assertEqual(len(dock.sessions), 2)
        window.run_command("termdock_close")
        self.assertEqual(len(dock.sessions), 1)
        self.pump(lambda: "$" in view.text and "at main.go" not in view.text, "second tab shown")

        # the shell picker must not lose focus to the panel (that closes it)
        window.focused = None
        dock.on_tab_click("menu")
        self.pump(lambda: getattr(window, "quick_panel", None), "shell picker")
        self.assertEqual(window.quick_panel, [["sh", "sh"]])
        self.assertIsNone(window.focused)

        view.run_command("termdock_paste")
        self.pump(lambda: "pasted" in view.text, "paste")

        # History is capped (scrollback_lines: 100 here): old lines are cut
        # from the top of the buffer in chunks, and their colours with them.
        for ch in "printf '\\033[35mfirst\\033[0m\\n'":
            view.run_command("termdock_text", {"character": ch})
        view.run_command("termdock_key", {"key": "enter"})
        for burst in ("a", "b", "c"):
            for ch in "seq 1 120; echo end-" + burst:
                view.run_command("termdock_text", {"character": ch})
            view.run_command("termdock_key", {"key": "enter"})
            self.pump(lambda: "\nend-%s\n" % burst in view.text, "burst " + burst)
        screen = dock.active.screen
        self.assertLessEqual(dock.history_lines, 164)
        self.assertGreaterEqual(dock.history_lines, 100)
        self.assertEqual(dock.history_lines, len(screen.history))
        lines = view.text.split("\n")
        self.assertEqual(lines[:dock.history_lines], [text for text, _ in screen.history])
        self.assertEqual(lines[dock.history_lines], " ")
        self.assertEqual(strip_row(), dock.history_lines)
        self.assertGreater(screen.history_base, 100)
        self.assertNotIn("first", [view.substr(r) for k, (rs, _, _) in view.regions.items()
                                   if k.startswith("tdh") for r in rs])
        self.assertTrue(all(b * 256 + 256 > screen.history_base for b in dock.history_keys))
        self.assertEqual(view.viewport_position(), (0.0, dock.history_lines * 20.0))

        # closing the last tab hides the panel (confirm_close is answered yes)
        window.run_command("termdock_close")
        self.pump(lambda: not dock.sessions, "last close")
        self.assertIsNone(window.active_panel())
        self.assertEqual(view.regions, {})


if __name__ == "__main__":
    unittest.main()
