"""Smoke test: drive termdock.py against a minimal fake of the Sublime API and
the real sidecar. This catches plumbing errors (wrong arguments, bad offsets);
it cannot prove how Sublime itself draws things.
"""

import importlib
import os
import queue
import shutil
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

    def erase_phantoms(self, key):
        self.erased_phantoms.append(key)

    def __init__(self, window):
        self._id, View._next = View._next, View._next + 1
        self._window = window
        self._settings = Settings()
        self.text = ""
        self.regions = {}
        self.annotations = {}   # region key -> (annotations, on_navigate)
        self.read_only = False
        self._sel = Selection()
        self._viewport = (0.0, 0.0)
        self.phantom_sets = []
        self.erased_phantoms = []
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
        if isinstance(point, Region):   # Sublime accepts a region as well
            point = point.begin()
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

    def add_regions(self, key, regions, scope="", icon="", flags=0,
                    annotations=None, annotation_color="", on_navigate=None, on_close=None):
        self.regions[key] = (list(regions), scope, flags)
        if annotations is not None:
            self.annotations[key] = (list(annotations), on_navigate)
        else:
            self.annotations.pop(key, None)

    def layout_to_text(self, xy):
        row = int(xy[1] // 20)
        start = self.text_point(row, 0)
        line = self.line(start)
        return min(line.begin() + int(xy[0] // 10), line.end())

    def window_to_layout(self, xy):
        return (float(xy[0]), float(xy[1]))   # window and layout coincide here

    def erase_regions(self, key):
        self.regions.pop(key, None)
        self.annotations.pop(key, None)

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
        if name == "append":   # Sublime's own command, used for new buffers
            self.text += args["characters"]
            return
        cls = "".join(p.title() for p in name.split("_")) + "Command"
        getattr(self.commands, cls)(self).run(object(), **(args or {}))

    def set_name(self, name):
        self.name = name

    def set_scratch(self, flag):
        self.scratch = flag

    def show(self, point):
        pass


_windows = []   # what sublime.windows() returns


class Window(object):
    def __init__(self):
        self.panel = None
        self._active_panel = None
        self.commands = None
        self.focused = None
        self._settings = Settings()
        _windows[:] = [self]

    def settings(self):
        return self._settings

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
        self.quick_panel_call = (items, on_select, args)

    def show_input_panel(self, caption, initial, on_done, on_change, on_cancel):
        self.input_panel = (caption, initial, on_done)

    def new_file(self):
        view = View(self)
        self.new_views = getattr(self, "new_views", []) + [view]
        return view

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
    sublime.LAYOUT_BELOW = 1
    sublime.ENCODED_POSITION = 1
    sublime.DRAW_NO_OUTLINE, sublime.DRAW_NO_FILL, sublime.DRAW_SOLID_UNDERLINE = 256, 32, 512
    sublime.platform = lambda: "linux"
    sublime.arch = lambda: "x64"
    sublime.packages_path = lambda: _tmp
    sublime.cache_path = lambda: os.path.join(_tmp, "cache")
    sublime.windows = lambda: list(_windows)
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
    sublime.seen_resources = seen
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
        # the sidecar serves a socket (the default); keep test leftovers brief
        "reattach_seconds": 5,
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
        if cls.td._sidecar is not None:
            cls.td._sidecar.stop()
        cls.td.plugin_unloaded()

    def setUp(self):
        # each test has its own window (all with id 1): start from no docks,
        # and from no generated colour schemes
        self.td._docks.clear()
        self.td._themes.clear()
        self.td._panel_focus.clear()
        sys.modules["sublime"].seen_resources.clear()
        shutil.rmtree(os.path.join(_tmp, "User", "TermDock"), ignore_errors=True)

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
        # A trailing blank line follows the last screen row.
        self.assertEqual(view.text.split("\n")[0], " ")
        self.assertEqual(view.text.count("\n"), 8)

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
        self.assertEqual(len(lines), hist + 1 + 7 + 1)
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
        # scrolling down past the live screen snaps straight back: the tab
        # strip never scrolls away upwards
        view.set_viewport_position((0, dock.history_lines * 20.0 + 60.0))
        dock.note_viewport()
        self.assertEqual(view.viewport_position(), (0.0, dock.history_lines * 20.0))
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


    def type_line(self, view, text):
        for ch in text:
            view.run_command("termdock_text", {"character": ch})
        view.run_command("termdock_key", {"key": "enter"})

    def test_links_mouse_and_live_hint(self):
        td = self.td
        td._docks.clear()
        window = self.window = Window()
        window.commands = td
        window.run_command("termdock_toggle")
        dock = td.dock_for(window)
        view = window.panel
        self.pump(lambda: "$" in view.text, "prompt")
        self.pump(lambda: dock.theme is not None, "theme")
        listener = td.TermdockListener()
        opened_urls = []
        real_open = td.webbrowser.open
        td.webbrowser.open = opened_urls.append
        self.addCleanup(setattr, td.webbrowser, "open", real_open)

        def cmd_click(point):
            return listener.on_text_command(
                view, "drag_select", {"event": {"x": point, "y": 0}, "additive": True})

        # -- OSC 8 hyperlinks ---------------------------------------------
        os.makedirs(os.path.join(_tmp, "sub dir"), exist_ok=True)
        target = os.path.join(_tmp, "sub dir", "a b.py")
        with open(target, "w") as handle:
            handle.write("x = 1\n")
        url_target = "file://" + target.replace(" ", "%%20")   # %% for printf
        self.type_line(view, r"printf 'see \033]8;;https://example.com/?q=1;r=2\033\\here\033]8;;\033\\ "
                             r"or \033]8;id=7;" + url_target + r"\033\\file\033]8;;\033\\ "
                             r"or \033]8;;file:///nope/missing\033\\gone\033]8;;\033\\\n'")
        self.pump(lambda: "\nsee here or file or gone" in view.text, "hyperlink output")
        self.pump(lambda: "tdl" in view.regions, "link underline")
        regions, scope, flags = view.regions["tdl"]
        self.assertEqual([view.substr(r) for r in regions], ["here", "file", "gone"])
        self.assertEqual(scope, td.LINK_SCOPE)
        line_start = view.text.index("\nsee here") + 1
        # the link text is not a URL itself: only OSC 8 knows where it goes
        self.assertEqual(cmd_click(line_start + 5), ("termdock_noop", {}))
        self.assertEqual(opened_urls, ["https://example.com/?q=1;r=2"])
        # file:// links open in Sublime; missing files are reported, not opened
        self.assertEqual(cmd_click(line_start + 13), ("termdock_noop", {}))
        self.assertEqual(window.opened, target)
        window.opened = None
        self.assertEqual(cmd_click(line_start + 21), ("termdock_noop", {}))
        self.assertIsNone(window.opened)
        # "see" is plain text next to a link: the regex fallback still applies
        self.assertEqual(cmd_click(line_start), ("termdock_noop", {}))
        self.pump(lambda: True, "cwd reply")

        # the line scrolls into history: its link and underline go with it
        self.type_line(view, "seq 1 12")
        self.pump(lambda: "\n12\n" in view.text and dock.history_lines > 0
                  and "see here" in "\n".join(view.text.split("\n")[:dock.history_lines]),
                  "link line in history")
        self.assertNotIn("here", [view.substr(r) for r in view.regions.get("tdl", ([], "", 0))[0]])
        history_links = [view.substr(r) for k, (rs, _, _) in view.regions.items()
                         if k.startswith("tdh") and k.endswith("l") for r in rs]
        self.assertEqual(history_links, ["here", "file", "gone"])
        line_start = view.text.index("see here")
        del opened_urls[:]
        self.assertEqual(cmd_click(line_start + 6), ("termdock_noop", {}))
        self.assertEqual(opened_urls, ["https://example.com/?q=1;r=2"])

        # -- quoted paths with spaces --------------------------------------
        self.type_line(view, "echo '\"sub dir/a b.py\":3 done'")
        self.pump(lambda: '\n"sub dir/a b.py":3 done' in view.text, "quoted path")
        point = view.text.index('\n"sub dir/a b.py":3') + 6
        window.opened = None
        self.assertEqual(cmd_click(point), ("termdock_noop", {}))
        self.pump(lambda: window.opened, "quoted path opened")
        self.assertEqual(window.opened, target + ":3:0")

        # -- the "back to live" hint while scrolled back ---------------------
        self.assertNotIn("tdlive", view.regions)
        view.set_viewport_position((0, 20.0))
        dock.note_viewport()
        self.assertFalse(dock.following)
        self.assertIn("tdlive", view.annotations)
        (content,), on_navigate = view.annotations["tdlive"]
        self.assertIn(">sh</span>", content)
        self.assertIn('href="live"', content)
        self.assertNotIn('href="next"', content)          # a single tab: no arrows
        hint_region = view.regions["tdlive"][0][0]
        self.assertEqual(view.rowcol(hint_region.a)[0], 1)  # on the top visible line
        # it follows the view as the user scrolls, without piling up
        view.set_viewport_position((0, 60.0))
        dock.note_viewport()
        self.assertEqual(view.rowcol(view.regions["tdlive"][0][0].a)[0], 3)
        # once the strip is back in view (here at the bottom of the panel)
        # the hint is not needed
        view.set_viewport_position((0, dock.history_lines * 20.0 - 150.0))
        dock.note_viewport()
        self.assertFalse(dock.following)
        self.assertNotIn("tdlive", view.regions)
        view.set_viewport_position((0, 20.0))
        dock.following = False
        dock.note_viewport()
        on_navigate = view.annotations["tdlive"][1]
        on_navigate("live")
        self.assertTrue(dock.following)
        self.assertNotIn("tdlive", view.regions)
        self.assertEqual(view.viewport_position(), (0.0, dock.history_lines * 20.0))

        # two tabs: the hint shows the position and switches tabs
        first = dock.active
        window.run_command("termdock_new", {"profile": "sh"})
        self.pump(lambda: "$" in view.text and "see here" not in view.text, "second tab")
        second = dock.active
        dock.on_tab_click("switch:" + first.id)
        view.set_viewport_position((0, 20.0))
        dock.note_viewport()
        (content,), on_navigate = view.annotations["tdlive"]
        self.assertIn("1/2", content)
        on_navigate("next")
        self.assertIs(dock.active, second)
        self.assertNotIn("tdlive", view.regions)   # the new tab is on its live screen
        window.run_command("termdock_close")
        self.pump(lambda: len(dock.sessions) == 1 and "see here" in view.text, "back to the first tab")

        # -- mouse reporting -------------------------------------------------
        def click(col, row, **extra):
            y = (dock.strip_line + 1 + row) * 20.0 + 5
            args = {"event": dict({"x": col * 10.0 + 5, "y": y, "button": 1}, **extra.pop("event", {}))}
            args.update(extra)
            return listener.on_text_command(view, "drag_select", args)

        # a shell does not ask for the mouse: clicks stay with Sublime
        self.assertIsNone(click(2, 1))
        self.type_line(view, r"printf '\033[?1049h\033[?1000h\033[?1006h'; cat -v")
        self.pump(lambda: dock.active.screen.mouse and dock.active.screen.alt, "mouse mode")
        listener.on_deactivated(view)
        window.focused = None
        self.assertIsNone(click(2, 1))      # reported, and still selectable
        self.assertIs(window.focused, view)
        self.assertTrue(dock.focused and dock.active.focused)
        self.assertTrue(td._panel_focus[window.id()])
        self.pump(lambda: "^[[<0;3;2M^[[<0;3;2m" in view.text, "click reported")
        self.assertIsNone(click(4, 0, event={"button": 2, "modifier_keys": {"alt": True, "shift": True}}))
        self.pump(lambda: "^[[<10;5;1M" in view.text, "right alt click reported")
        # shift+click still selects; clicks on the tab strip are not the program's
        self.assertIsNone(click(2, 1, extend=True))
        self.assertIsNone(click(2, -1))
        # the wheel becomes wheel events at the last click
        view.set_viewport_position((0, dock.home_y() - 20.0))
        dock.note_viewport()
        self.pump(lambda: "^[[<64;5;1M" in view.text, "wheel reported")
        # the setting turns it off
        sys.modules["sublime"].conf["mouse_reporting"] = False
        self.addCleanup(sys.modules["sublime"].conf.pop, "mouse_reporting", None)
        self.assertIsNone(click(2, 1))
        sys.modules["sublime"].conf["mouse_reporting"] = True
        view.run_command("termdock_key", {"key": "c", "mods": ["ctrl"]})
        self.pump(lambda: view.text.rstrip().endswith("$"), "prompt after cat")
        self.type_line(view, r"printf '\033[?1000l\033[?1049l'")
        self.pump(lambda: not dock.active.screen.mouse and not dock.active.screen.alt, "mouse off")
        self.assertIsNone(click(2, 1))

        window.run_command("termdock_close")
        self.pump(lambda: not dock.sessions, "last close")

    def test_click_and_show_focus(self):
        td = self.td
        window = self.window = Window()
        window.commands = td
        window.run_command("termdock_toggle")
        dock, view = td.dock_for(window), window.panel
        self.pump(lambda: "$" in view.text, "prompt")
        self.assertTrue(dock.focused and dock.active.focused)
        self.assertTrue(td._panel_focus[window.id()])
        listener = td.TermdockListener()

        for extra in ({}, {"extend": True}, {"by": "words"}):
            with self.subTest(extra=extra):
                listener.on_deactivated(view)
                self.assertFalse(td._panel_focus[window.id()])
                window.focused = None
                view.sel().clear()
                view.sel().add(Region(1, 3))
                args = {"event": {"x": 1, "y": 20}}
                args.update(extra)
                self.assertIsNone(listener.on_text_command(view, "drag_select", args))
                self.assertIs(window.focused, view)
                self.assertTrue(dock.focused and dock.active.focused)
                self.assertEqual((view.sel()[0].a, view.sel()[0].b), (1, 3))

        # Output arriving just after a press must not snap the caret back to
        # the terminal cursor: that would move the anchor of a drag-select.
        view.sel().clear()
        view.sel().add(Region(1, 1))
        listener.on_text_command(view, "drag_select", {"event": {"x": 1, "y": 20}})
        self.type_line(view, "echo during-press")
        self.pump(lambda: "\nduring-press\n" in view.text, "output during press")
        held = view.sel()[0].a
        self.assertNotEqual(held, dock.cursor_point())
        dock.pointer_until = 0
        dock.place_cursor()
        self.assertEqual(view.sel()[0].a, dock.cursor_point())

        self.type_line(view, "echo focused-input")
        self.pump(lambda: "\nfocused-input\n" in view.text, "input after selection")
        self.assertTrue(all(region.empty() for region in view.sel()))
        window.run_command("termdock_toggle")
        self.assertFalse(dock.visible() or dock.focused or dock.active.focused)
        self.assertFalse(td._panel_focus[window.id()])
        window.focused = None
        dock.show(focus=False)
        self.assertIsNone(window.focused)
        self.assertFalse(dock.focused)
        dock.show()
        self.assertIs(window.focused, view)
        self.assertTrue(dock.focused and dock.active.focused)
        listener.on_pre_close_window(window)
        self.assertNotIn(window.id(), td._panel_focus)

    def test_new_dock_clears_stale_tab_phantoms(self):
        td = self.td
        window = self.window = Window()
        window.commands = td
        dock = td.dock_for(window)
        self.assertEqual(dock.view.erased_phantoms, ["termdock_tabs", "termdock_images"])

    def test_caret_returns_to_terminal_cursor_after_click(self):
        td = self.td
        window = self.window = Window()
        window.commands = td
        dock = td.dock_for(window)
        session = td.Session(dock, {"name": "test", "cmd": ["sh"]})
        dock.sessions.append(session)
        dock.activate(session)
        window.active_panel = lambda: td.PANEL_ID
        session.screen.apply({"n": 3, "cur": {"x": 2, "y": 1, "vis": True},
                              "rows": [{"y": 0, "t": "one"}, {"y": 1, "t": "$ "}]})
        dock.paint(None)
        want = dock.view.text_point(dock.strip_line + 2, 0) + 2
        sel = dock.view.sel()
        sel.clear()
        sel.add(td.sublime.Region(1, 1))      # a click elsewhere
        td.TermdockListener().on_selection_modified(dock.view)
        self.assertEqual([(r.a, r.b) for r in sel], [(1, 1)])   # waits out a drag
        dock._restore_later(dock.restore_token)
        self.assertEqual([(r.a, r.b) for r in sel], [(want, want)])
        sel.clear()
        sel.add(td.sublime.Region(1, 3))      # a selection to copy stays
        td.TermdockListener().on_selection_modified(dock.view)
        self.assertEqual([(r.a, r.b) for r in sel], [(1, 3)])
        dock._restore_later(dock.restore_token)
        self.assertEqual([(r.a, r.b) for r in sel], [(1, 3)])
        # output that rewrites the selected row must not drop the selection
        row = dock.view.text_point(dock.strip_line + 1, 0)
        sel.clear()
        sel.add(td.sublime.Region(row, row + 3))
        delta = session.screen.apply({"n": 3, "rows": [{"y": 0, "t": "ONE"}]})
        dock.paint(delta)
        self.assertEqual(dock.view.substr(dock.view.line(row)), "ONE")
        self.assertEqual([(r.a, r.b) for r in sel], [(row, row + 3)])

    def test_inline_image_shows_in_a_phantom_below_its_line(self):
        td = self.td
        window = self.window = Window()
        window.commands = td
        dock = td.dock_for(window)
        session = td.Session(dock, {"name": "test", "cmd": ["sh"]})
        dock.sessions.append(session)
        dock.activate(session)
        td._sessions[session.id] = session
        self.addCleanup(td._sessions.pop, session.id, None)
        td._dispatch({"ev": "image", "id": session.id, "iid": 1, "data": "iVBORw0KGgo=",
                      "w": 2000, "h": 1000, "args": {}})
        td._dispatch({"ev": "frame", "id": session.id, "n": 3, "img": [{"i": 1, "line": 1}],
                      "rows": [{"y": 0, "t": "a"}, {"y": 1, "t": "b"}, {"y": 2, "t": "c"}]})
        shown = dock.image_phantoms.phantoms
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0].region.begin(), dock.view.text_point(dock.strip_line + 2, 0))
        # too big for the panel (90% of its height is the limit): scaled down, same shape
        self.assertIn('width="324" height="162"', shown[0].content)
        self.assertIn("data:image/png;base64,iVBORw0KGgo=", shown[0].content)
        # a clear drops it
        td._dispatch({"ev": "frame", "id": session.id, "n": 3, "reset": True, "rows": []})
        self.assertEqual(dock.image_phantoms.phantoms, [])

    def test_background_fills_only_gaps_between_coloured_runs(self):
        td = self.td
        window = self.window = Window()
        window.commands = td
        dock = td.dock_for(window)
        session = td.Session(dock, {"name": "test", "cmd": ["sh"]})
        dock.sessions.append(session)
        dock.activate(session)
        delta = session.screen.apply({"n": 2, "rows": [
            {"y": 0, "t": "ab colored cd", "r": [[3, 7, "1", "", 0]]},
            {"y": 1, "t": "plain"},
        ]})
        dock.paint(None)
        spans = []
        for key, (regions, scope, _) in dock.view.regions.items():
            if scope == td.styles.BACKGROUND_SCOPE:
                spans += [(r.begin(), r.end()) for r in regions]
        base = dock.view.text_point(dock.strip_line + 1, 0)
        self.assertIn((base, base + 3), spans)
        self.assertIn((base + 10, base + 14), spans)   # includes the line break
        self.assertIn((0, 2), spans)                    # the tab strip line
        for begin, end in spans:
            self.assertFalse(begin < base + 10 and end > base + 3 and (begin, end) != (base, base + 3))
        self.assertTrue(delta is not None)

    def test_caret_follows_cursor_even_past_blanks_and_at_startup(self):
        td = self.td
        window = self.window = Window()
        window.commands = td
        dock = td.dock_for(window)
        session = td.Session(dock, {"name": "test", "cmd": ["sh"]})
        dock.sessions.append(session)
        dock.activate(session)
        session.screen.apply({"n": 2, "cur": {"x": 4, "y": 0, "vis": True}, "rows": [{"y": 0, "t": "$"}]})
        dock.paint(None)
        base = dock.view.text_point(dock.strip_line + 1, 0)
        self.assertEqual([(r.begin(), r.end()) for r in dock.view.sel()], [(base + 4, base + 4)])
        session.screen.cursor = None
        dock.place_cursor(force=True)
        self.assertEqual(len(dock.view.sel()), 0)   # hidden by the program: no stray caret
        session.screen.rows[0] = ("", [])
        dock.place_cursor(force=True)
        self.assertEqual([(r.begin(), r.end()) for r in dock.view.sel()], [(base, base)])

    def test_sidecar_lookup_for_installed_packages(self):
        import zipfile
        td, sub = self.td, sys.modules["sublime"]
        names = ("termdockd-linux-amd64", "termdockd")

        # Unpacked by Package Control: zipfile drops the exec bit; it is restored.
        plain = os.path.join(_tmp, "termdockd-noexec")
        shutil.copy(BINARY, plain)
        os.chmod(plain, 0o644)
        self.assertEqual(td._ensure_executable(plain), plain)
        self.assertTrue(os.access(plain, os.X_OK))

        # Left zipped in Installed Packages: copied out to the cache once.
        archive = os.path.join(_tmp, "TermDock.sublime-package")
        with zipfile.ZipFile(archive, "w") as zf:
            zf.write(BINARY, "bin/termdockd-linux-amd64")
        sub.cache_path = lambda: os.path.join(_tmp, "cache")
        try:
            path = td._extract_from_package(archive, names)
            self.assertTrue(path.startswith(os.path.join(_tmp, "cache", "TermDock")))
            self.assertTrue(os.access(path, os.X_OK))
            with open(path, "rb") as a, open(BINARY, "rb") as b:
                self.assertEqual(a.read(), b.read())
            self.assertEqual(td._extract_from_package(archive, names), path)
            self.assertIsNone(td._extract_from_package(archive, ("termdockd-nope",)))
            self.assertIsNone(td._extract_from_package(plain, names))  # not a zip
        finally:
            del sub.cache_path

    def test_attention(self):
        td, conf = self.td, sys.modules["sublime"].conf
        window = self.window = Window()
        window.commands = td
        window.run_command("termdock_toggle")
        dock = td.dock_for(window)
        view = window.panel
        self.pump(lambda: "$" in view.text, "prompt")
        first = dock.active
        window.run_command("termdock_new", {"profile": "sh"})
        self.pump(lambda: dock.active is not first and "$" in view.text, "second prompt")
        second = dock.active
        sent = []
        real_notify, td._desktop_notify = td._desktop_notify, lambda t, b: sent.append((t, b))
        listener = td.TermdockListener()

        def strip():
            return dock.phantoms.phantoms[0].content

        try:
            # a notification from a background tab marks it and notifies
            first.send("text", text="printf '\\033]9;4;1;50\\007\\033]9;turn done\\007'\r")
            self.pump(lambda: first.attention == "turn done", "notification")
            self.assertEqual(sent, [("sh (TermDock)", "turn done")])
            self.assertIn('class="alert"', strip())
            # OSC 777 carries its own title
            first.send("text", text="printf '\\033]777;notify;Codex;needs approval\\007'\r")
            self.pump(lambda: first.attention == "needs approval", "OSC 777")
            self.assertEqual(sent[-1], ("Codex (TermDock)", "needs approval"))

            # looking at the tab clears the mark; focus reaches the program
            dock.activate(first)
            self.assertIsNone(first.attention)
            self.assertNotIn('class="alert"', strip())
            listener.on_activated(view)
            self.assertTrue(dock.focused and first.focused and not second.focused)

            # while it is in front of the user, a bell is not news
            first.send("text", text="printf '\\a'; echo rang1\r")
            self.pump(lambda: "rang1" in view.text.split("\n", 1)[1].replace("echo rang1", ""), "bell 1")
            self.assertIsNone(first.attention)

            # the panel loses focus: bells mark the tab, but no desktop popup
            # unless "bell" asks for one
            listener.on_deactivated(view)
            self.assertFalse(first.focused)
            first.send("text", text="printf '\\a'\r")
            self.pump(lambda: first.attention == "bell", "bell 2")
            self.assertEqual(len(sent), 2)
            listener.on_activated(view)
            self.assertIsNone(first.attention)

            conf["bell"] = "none"
            listener.on_deactivated(view)
            first.send("text", text="printf '\\a'; echo rang3\r")
            self.pump(lambda: view.text.count("rang3") >= 2, "bell 3")
            self.assertIsNone(first.attention)
            conf["notifications"] = "status"
            first.send("text", text="printf '\\033]9;quiet\\007'\r")
            self.pump(lambda: first.attention == "quiet", "status-only notification")
            self.assertEqual(len(sent), 2)
        finally:
            td._desktop_notify = real_notify
            conf.pop("bell", None)
            conf.pop("notifications", None)
            dock.close_all()
            self.pump(lambda: not dock.sessions, "closed")

    def test_commands_and_events(self):
        td, sub = self.td, sys.modules["sublime"]
        td._docks.clear()
        window = self.window = Window()
        window.commands = td
        conf = sub.conf
        saved = {k: conf.get(k) for k in ("tab_title", "themes", "theme", "default_profile")}

        def restore():
            for key, value in saved.items():
                if value is None:
                    conf.pop(key, None)
                else:
                    conf[key] = value
        self.addCleanup(restore)
        statuses = []
        real_status = sub.status_message
        sub.status_message = statuses.append
        self.addCleanup(setattr, sub, "status_message", real_status)

        window.run_command("termdock_toggle")
        dock = td.dock_for(window)
        view = window.panel
        self.pump(lambda: "$" in view.text, "prompt")
        first = dock.active

        def tabs():
            return dock.phantoms.phantoms[0].content

        # the program's title (OSC 2) names the tab when tab_title is "title"
        conf["tab_title"] = "title"
        self.type_line(view, r"printf '\033]2;my title\007'")
        self.pump(lambda: first.title == "my title", "title")
        self.assertIn("my title</a>", tabs())
        # a name given by the user wins; an empty name gives the title back
        window.run_command("termdock_rename")
        caption, initial, done = window.input_panel
        self.assertEqual(initial, "my title")
        done("  build  ")
        self.assertEqual(first.label(), "build")
        self.assertIn("build</a>", tabs())
        self.assertIs(window.focused, view)
        done("   ")
        self.assertEqual(first.label(), "my title")

        # BEL shows in the status bar while the panel is unfocused.
        td.TermdockListener().on_deactivated(view)
        self.type_line(view, r"printf '\007'")
        self.pump(lambda: any("bell" in m for m in statuses), "bell")
        self.assertEqual(first.attention, "bell")
        td.TermdockListener().on_activated(view)
        self.assertIsNone(first.attention)

        # output in a background tab marks it with a dot until it is shown
        window.run_command("termdock_new", {"profile": "sh"})
        second = dock.active
        self.assertIsNot(second, first)
        self.pump(lambda: any(t.startswith("$") for t, _ in second.screen.rows), "second prompt")
        first.send("text", text="echo bg\r")
        self.pump(lambda: first.unseen, "unseen output")
        self.assertIn('class="dot"', tabs())
        window.run_command("termdock_cycle", {"step": 1})     # wraps around
        self.assertIs(dock.active, first)
        self.assertFalse(first.unseen)
        self.assertNotIn('class="dot"', tabs())
        window.run_command("termdock_cycle", {"step": -1})
        self.assertIs(dock.active, second)
        window.run_command("termdock_close")       # closes once the program exits
        self.pump(lambda: len(dock.sessions) == 1, "second tab closed")
        self.assertIs(dock.active, first)

        # keyboard scrolling: a page, the top, and back past the bottom
        self.type_line(view, "seq 1 40")
        self.pump(lambda: "\n40\n" in view.text, "seq output")
        home = dock.home_y()
        view.run_command("termdock_scroll", {"pages": 1})
        self.assertFalse(dock.following)
        self.assertEqual(view.viewport_position()[1], home - (180.0 - 40.0))
        view.run_command("termdock_scroll", {"to": "top"})
        self.assertEqual(view.viewport_position(), (0.0, 0.0))
        view.run_command("termdock_scroll", {"lines": -1000})
        self.assertTrue(dock.following)
        self.assertEqual(view.viewport_position(), (0.0, home))

        # the whole scrollback in a normal buffer
        window.run_command("termdock_open_scrollback")
        self.pump(lambda: getattr(window, "new_views", None), "scrollback buffer")
        dump = window.new_views[0]
        self.assertIn("\n1\n2\n", dump.text)
        self.assertIn("\n40\n", dump.text)
        self.assertEqual(dump.name, "my title scrollback")
        self.assertTrue(dump.scratch)

        # send the current line (empty selection) from an editor view
        editor = View(window)
        editor.text = "echo from-editor\nnot this"
        editor.sel().add(Region(3, 3))
        td.TermdockSendSelectionCommand(editor).run(None)
        self.pump(lambda: "\nfrom-editor\n" in view.text, "selection sent")
        self.assertNotIn("not this", view.text)

        # errors reach the status bar; events for unknown sessions are ignored
        td._dispatch({"ev": "error", "id": "zz", "msg": "boom"})
        self.assertIn("TermDock: boom", statuses)
        td._dispatch({"ev": "frame", "id": "zz", "rows": []})
        td._dispatch({"ev": "exit", "id": "zz", "code": 1})

        # theme picker: previews while moving, restores on cancel, saves on pick
        conf["themes"] = {"Mono": {"background": "#000000", "foreground": "#ffffff"}}
        conf["theme"] = "auto"
        window.run_command("termdock_select_theme")
        items, on_select, args = window.quick_panel_call
        self.assertEqual([i[0] for i in items], ["auto", "Mono"])
        args[2](1)
        self.assertEqual(conf["theme"], "Mono")
        on_select(-1)
        self.assertEqual(conf["theme"], "auto")
        window.run_command("termdock_select_theme")
        window.quick_panel_call[1](1)
        self.assertEqual(conf["theme"], "Mono")
        conf["theme"] = "auto"

        # default shell picker keeps the choices made for other platforms
        conf["default_profile"] = {"osx": "zsh"}
        window.run_command("termdock_select_default_shell")
        items, on_select, _ = window.quick_panel_call
        self.assertEqual(items, [["sh", "sh"]])
        on_select(-1)
        self.assertEqual(conf["default_profile"], {"osx": "zsh"})
        on_select(0)
        self.assertEqual(conf["default_profile"], {"osx": "zsh", "linux": "sh"})
        conf["default_profile"] = "x"
        window.run_command("termdock_select_default_shell")
        window.quick_panel_call[1](0)
        self.assertEqual(conf["default_profile"], "sh")

        # closing the window closes its terminals
        listener = td.TermdockListener()
        listener.on_activated(view)
        self.assertTrue(td._panel_focus[window.id()])
        window.run_command("termdock_new", {"profile": "sh"})
        self.assertEqual(len(dock.sessions), 2)
        listener.on_pre_close_window(window)
        self.assertIsNone(td.dock_for(window, create=False))
        self.pump(lambda: not dock.sessions, "sessions closed with the window")

        # if the sidecar dies, its tabs go away; the next terminal restarts it
        window.run_command("termdock_toggle")
        dock = td.dock_for(window)
        self.pump(lambda: dock.sessions and "$" in window.panel.text, "new dock")
        old = td._sidecar
        if isinstance(old, td.SocketSidecar):
            self.pump(lambda: old.pid, "sidecar hello")
            os.kill(old.pid, 9)
        else:
            old.proc.kill()
        self.pump(lambda: not dock.sessions, "tabs closed with the sidecar")
        window.run_command("termdock_new", {"profile": "sh"})
        self.assertIsNot(td._sidecar, old)
        self.pump(lambda: "$" in window.panel.text, "prompt from a new sidecar")
        window.run_command("termdock_close")
        self.pump(lambda: not dock.sessions, "last close")

    # -- builds, the plugin API and surviving a reload ----------------------

    def _new_window(self):
        window = self.window = Window()
        window.commands = self.td
        return window

    def _pid_gone(self, pid):
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return True
            time.sleep(0.02)
        return False

    def test_exec_runs_a_build_in_a_tab(self):
        td = self.td
        window = self._new_window()
        window.run_command("termdock_new", {"profile": "sh"})
        dock, view = td.dock_for(window), window.panel
        shell = dock.active
        self.pump(lambda: "$" in view.text, "prompt")

        regex = r"^(..[^:]*):([0-9]+):?([0-9]+)?:? (.*)$"
        window.run_command("termdock_exec", {
            "shell_cmd": "echo \"src/a.go:3:1: boom $GREETING\"; exit 2",
            "env": {"GREETING": "hi"}, "file_regex": regex, "working_dir": _tmp,
        })
        build = dock.active
        self.assertIsNot(build, shell)
        self.assertEqual(build.tag, "termdock-exec:Build")
        # builds do not take keyboard focus from the editor
        self.pump(lambda: build.exited, "build finished")
        self.assertIn("src/a.go:3:1: boom hi", view.text)
        self.assertEqual(build.exit_code, 2)
        self.assertEqual(build.label(), "Build \u2717 2")
        self.assertEqual(view.settings().get("result_file_regex"), regex)
        self.assertEqual(view.settings().get("result_base_dir"), _tmp)

        # running it again reuses the tab, in the same place
        window.run_command("termdock_exec", {"cmd": ["sh", "-c", "echo second-run"]})
        again = dock.active
        self.assertIsNot(again, build)
        self.assertEqual(dock.sessions, [shell, again])
        self.pump(lambda: again.exited, "second build")
        self.assertEqual(again.label(), "Build \u2713")
        self.assertIn("second-run", view.text)
        # no regex this time: the panel's is cleared
        self.assertIsNone(view.settings().get("result_file_regex"))

        # Build: Cancel calls the target with kill
        window.run_command("termdock_exec", {"shell_cmd": "echo started; sleep 30"})
        running = dock.active
        self.pump(lambda: "started" in view.text, "build started")
        window.run_command("termdock_exec", {"kill": True})
        self.pump(lambda: running.exited, "cancelled build")
        self.assertNotEqual(running.exit_code, 0)

        # switching to the shell takes the build's regex off the panel
        window.run_command("termdock_exec", {"shell_cmd": "true", "file_regex": regex})
        self.pump(lambda: dock.active.exited, "build with regex")
        dock.activate(shell)
        self.assertIsNone(view.settings().get("result_file_regex"))
        # update_phantoms_only calls (Sublime re-showing errors) start nothing
        window.run_command("termdock_exec", {"update_phantoms_only": True})
        self.assertEqual(len(dock.sessions), 2)
        dock.close_all()

    def test_open_and_send_api(self):
        td = self.td
        window = self._new_window()
        window.run_command("termdock_open", {
            "cmd": ["sh"], "env": {"PS1": "> "}, "tag": "repl", "title": "REPL",
            "focus": False})
        dock, view = td.dock_for(window), window.panel
        repl = dock.find("repl")
        self.assertEqual(repl.label(), "REPL")
        self.pump(lambda: ">" in view.text, "repl prompt")
        window.run_command("termdock_send", {"tag": "repl", "text": "echo via-$((40+2))", "enter": True})
        self.pump(lambda: "\nvia-42" in view.text, "sent text")

        # the same tag shows the running tab instead of opening another
        window.run_command("termdock_open", {"profile": "sh", "title": "Mine"})
        mine = dock.active
        self.assertEqual(mine.label(), "Mine")
        window.run_command("termdock_open", {"cmd": ["sh"], "tag": "repl"})
        self.assertIs(dock.active, repl)
        self.assertEqual(len(dock.sessions), 2)

        # sending to an unknown tag does nothing
        window.run_command("termdock_send", {"tag": "nope", "text": "x"})
        window.run_command("termdock_close", {"tag": "repl"})
        self.pump(lambda: repl not in dock.sessions, "tagged tab closed")
        dock.close_all()

    def test_reload_keeps_terminals_running(self):
        td = self.td
        window = self._new_window()
        window.run_command("termdock_new", {"profile": "sh"})
        dock, view = td.dock_for(window), window.panel
        first = dock.active
        self.pump(lambda: "$" in view.text, "prompt")
        self.type_line(view, "echo before-reload")
        self.pump(lambda: "\nbefore-reload" in view.text, "output")
        first.name = "kept name"
        # a build that ends while the plugin is away
        window.run_command("termdock_exec", {"shell_cmd": "sleep 0.4; echo build-done; exit 3"})
        build = dock.active
        dock.activate(first)
        first_id, build_id = first.id, build.id
        pid = td._sidecar.pid

        td.plugin_unloaded()                       # Sublime reloads the plugin...
        state = window.settings().get(td.STATE_KEY)
        self.assertEqual([t["id"] for t in state["tabs"]], [first_id, build_id])
        self.assertIsNone(td._sidecar)
        os.kill(pid, 0)                            # ...the sidecar keeps running
        time.sleep(0.8)
        td.plugin_loaded()                         # ...and the new module reattaches

        dock = td.dock_for(window, create=False)
        self.assertIsNotNone(dock)
        self.assertEqual([s.id for s in dock.sessions], [first_id, build_id])
        first, build = dock.sessions
        self.assertIs(dock.active, first)
        self.assertEqual(first.label(), "kept name")
        self.pump(lambda: "\nbefore-reload" in view.text, "screen after reattach")
        self.type_line(view, "echo after-reload")
        self.pump(lambda: "\nafter-reload" in view.text, "the shell still works")
        # the build that ended meanwhile keeps its tab and its exit code
        self.pump(lambda: build.exited, "build seen as ended")
        self.assertEqual(build.label(), "Build \u2717 3")
        dock.activate(build)
        self.pump(lambda: "build-done" in view.text, "the ended build's output")
        # new tabs do not reuse restored ids
        window.run_command("termdock_new", {"profile": "sh"})
        self.assertNotIn(dock.active.id, (first_id, build_id))
        dock.close_all()

    def test_restart_stops_the_old_sidecar(self):
        td = self.td
        window = self._new_window()
        window.run_command("termdock_new", {"profile": "sh"})
        dock, view = td.dock_for(window), window.panel
        self.pump(lambda: "$" in view.text, "prompt")
        pid = td._sidecar.pid
        td.plugin_unloaded()
        # a different plugin host (Sublime was restarted) finds the old state
        state = dict(window.settings().get(td.STATE_KEY), pid=-1)
        window.settings().set(td.STATE_KEY, state)
        td.plugin_loaded()
        self.assertIsNone(td.dock_for(window, create=False))
        self.assertIsNone(window.settings().get(td.STATE_KEY))
        self.assertTrue(self._pid_gone(pid), "old sidecar still running")

    def test_old_sidecar_protocol_is_refused(self):
        td = self.td
        window = self._new_window()
        window.run_command("termdock_new", {"profile": "sh"})
        dock = td.dock_for(window)
        self.pump(lambda: td._sidecar.pid, "hello")
        with self.assertRaises(AssertionError) as caught:   # the fake error_message raises
            td._dispatch({"ev": "hello", "version": "0.0.1"})
        self.assertIn("protocol 1", str(caught.exception))
        self.assertIn("make build", str(caught.exception))
        self.assertIsNone(td._sidecar)
        self.assertEqual(dock.sessions, [])


if __name__ == "__main__":
    unittest.main()
