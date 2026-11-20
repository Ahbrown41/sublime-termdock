"""TermDock: a tabbed terminal dock for Sublime Text 4.

The heavy lifting (PTYs, VT emulation, scrollback) happens in the Go sidecar
under sidecar/. This file is the thin UI layer: it paints the frames the
sidecar sends into an output panel, forwards keys, and manages tabs.
"""

import html
import itertools
import json
import os
import re
import shutil

import sublime
import sublime_plugin

import webbrowser

from .termdock_lib import links, styles
from .termdock_lib.client import Screen, Sidecar

PANEL = "termdock"
PANEL_ID = "output." + PANEL
SETTINGS_FILE = "TermDock.sublime-settings"
PREFS_FILE = "Preferences.sublime-settings"
# Blank lines kept above the tab strip when wheel scrolling is on. They give
# the panel room to scroll natively, which is how a wheel turn is noticed.
WHEEL_PAD_LINES = 40
WHEEL_POLL_MS = 30
# Extra lines of headroom so the tab strip phantom never forces a scroll.
SLACK_LINES = 1
POLL_MS = 250

_sidecar = None
_docks = {}         # window id -> Dock
_sessions = {}      # session id -> Session
_themes = {}        # theme name -> Theme
_ids = itertools.count(1)

NO_UNDO = getattr(sublime, "NO_UNDO", 0)


def settings():
    return sublime.load_settings(SETTINGS_FILE)


def option(key, default=None, window=None):
    """A TermDock setting, letting the window's project override it:
    {"settings": {"termdock": {"default_profile": "zsh"}}} in .sublime-project."""
    if window is not None:
        data = window.project_data() or {}
        project = (data.get("settings") or {}).get("termdock") or {}
        if key in project:
            return project[key]
    value = settings().get(key)
    return default if value is None else value


# --------------------------------------------------------------------------
# sidecar
# --------------------------------------------------------------------------

def _sidecar_path():
    configured = settings().get("sidecar_path")
    if configured:
        return os.path.expanduser(configured)
    goos = {"osx": "darwin"}.get(sublime.platform(), sublime.platform())
    goarch = {"x64": "amd64", "x32": "386"}.get(sublime.arch(), sublime.arch())
    exe = ".exe" if goos == "windows" else ""
    bin_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")
    for name in ("termdockd-%s-%s%s" % (goos, goarch, exe), "termdockd" + exe):
        candidate = os.path.join(bin_dir, name)
        if os.path.isfile(candidate):
            return candidate
    return shutil.which("termdockd")


def sidecar():
    """Return the running sidecar, starting it on first use (None on failure)."""
    global _sidecar
    if _sidecar is not None and _sidecar.alive():
        return _sidecar
    path = _sidecar_path()
    if not path:
        sublime.error_message(
            "TermDock: the termdockd sidecar was not found.\n\n"
            "Build it with `make build` in the TermDock package folder (needs Go), "
            "or set \"sidecar_path\" in the TermDock settings."
        )
        return None
    proc = Sidecar(
        path,
        lambda event: sublime.set_timeout(lambda: _dispatch(event), 0),
        lambda: sublime.set_timeout(_sidecar_gone, 0),
    )
    try:
        proc.start()
    except OSError as exc:
        sublime.error_message("TermDock: could not start %s\n\n%s" % (path, exc))
        return None
    _sidecar = proc
    return proc


def _sidecar_gone():
    for session in list(_sessions.values()):
        session.dock.remove(session)


def _dispatch(event):
    session = _sessions.get(event.get("id"))
    kind = event.get("ev")
    if kind == "error":
        print("TermDock:", event.get("msg"))
        sublime.status_message("TermDock: %s" % event.get("msg"))
        return
    if session is None:
        return
    dock = session.dock
    if kind == "frame":
        changed = session.screen.apply(event)
        if dock.active is session:
            dock.paint(changed)
        elif event.get("rows") and not session.unseen:
            session.unseen = True
            dock.draw_tabs()
    elif kind == "title":
        session.title = event.get("title") or ""
        dock.draw_tabs()
    elif kind == "cwd":
        session.cwd = links.cwd_path(event.get("cwd")) or session.cwd
        if event.get("asked") and session.pending_link:
            target, session.pending_link = session.pending_link, None
            dock.open_file(session, *target)
    elif kind == "bell":
        if option("bell", "status") == "status":
            sublime.status_message("TermDock: bell (%s)" % session.label())
    elif kind == "exit":
        code = event.get("code", 0)
        if code:
            sublime.status_message("TermDock: %s exited with code %s" % (session.label(), code))
        keep = option("close_on_exit", "always")
        if not session.closing and (keep == "never" or (keep == "success" and code)):
            # keep the tab so the last output can still be read
            _sessions.pop(session.id, None)
            session.exited = True
            dock.draw_tabs()
            if dock.active is session:
                dock.place_cursor()
        else:
            dock.remove(session)
    elif kind == "dump":
        dock.show_dump(session, event.get("text", ""))


# --------------------------------------------------------------------------
# themes
# --------------------------------------------------------------------------

class Theme(object):
    """A palette plus the generated colour scheme file that renders it."""

    def __init__(self, name):
        self.name = name
        self.palette = None
        self.styles = {}  # scope -> Style
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "theme"
        self.file = os.path.join(sublime.packages_path(), "User", "TermDock", slug + ".hidden-color-scheme")
        self.resource = "Packages/User/TermDock/%s.hidden-color-scheme" % slug

    def set_palette(self, palette):
        """Returns True when the colours changed (the scheme was rewritten)."""
        if self.palette is not None and self.palette.key() == palette.key():
            return False
        self.palette = palette
        self.styles = {}
        self.write()
        return True

    def ensure(self, wanted):
        """Make sure every Style in wanted has a rule in the scheme file."""
        fresh = [st for st in wanted if st.scope() not in self.styles]
        if not fresh:
            return
        for st in fresh:
            self.styles[st.scope()] = st
        self.write()

    def write(self):
        doc = styles.scheme("TermDock " + self.name, self.palette, self.styles.values())
        os.makedirs(os.path.dirname(self.file), exist_ok=True)
        # Written in place (no temp file + rename): Sublime's file watcher
        # tracks this path and a rename can make it lose the resource.
        with open(self.file, "w", encoding="utf-8") as handle:
            json.dump(doc, handle)


def _editor_style(window, panel):
    """view.style() of the user's own colour scheme (not our generated one)."""
    view = window.active_view()
    if view is not None and not view.settings().get("termdock_view"):
        return view.style()
    for candidate in window.views():
        if not candidate.settings().get("termdock_view"):
            return candidate.style()
    # No editor view to ask: briefly drop our scheme from the panel.
    current = panel.settings().get("color_scheme")
    panel.settings().erase("color_scheme")
    try:
        return panel.style()
    finally:
        if current:
            panel.settings().set("color_scheme", current)


def theme_for(name, window, panel):
    """Return the Theme called name, with its palette up to date."""
    configured = settings().get("themes") or {}
    if name != "auto" and name not in configured:
        name = "auto"
    theme = _themes.get(name)
    if theme is None:
        theme = _themes[name] = Theme(name)
    if name == "auto":
        palette = styles.palette_from_style(_editor_style(window, panel))
    else:
        palette = styles.palette_from_theme(configured[name])
    styles.apply_overrides(palette, option("theme_overrides", {}, window))
    theme.set_palette(palette)
    return theme


# --------------------------------------------------------------------------
# profiles
# --------------------------------------------------------------------------

def available_profiles():
    """Profiles from the settings that apply to this platform and are installed."""
    result = []
    for profile in settings().get("profiles") or []:
        platforms = profile.get("platforms")
        if platforms and sublime.platform() not in platforms:
            continue
        cmd = profile.get("cmd")
        if isinstance(cmd, str):
            cmd = [cmd]
        if not cmd or not profile.get("name"):
            continue
        if not shutil.which(os.path.expanduser(cmd[0])):
            continue
        result.append(dict(profile, cmd=cmd))
    return result


def default_profile(profiles, window=None):
    wanted = option("default_profile", None, window)
    if isinstance(wanted, dict):
        wanted = wanted.get(sublime.platform())
    for profile in profiles:
        if profile["name"] == wanted:
            return profile
    return profiles[0] if profiles else None


def _start_dir(window):
    variables = window.extract_variables()
    order = {
        "project": ("folder", "file_path"),
        "file": ("file_path", "folder"),
        "home": (),
    }.get(option("start_directory", "project", window), ("folder", "file_path"))
    for key in order:
        path = variables.get(key)
        if path and os.path.isdir(path):
            return path
    return os.path.expanduser("~")


# --------------------------------------------------------------------------
# sessions and the dock
# --------------------------------------------------------------------------

class Session(object):
    def __init__(self, dock, profile):
        self.id = "s%d" % next(_ids)
        self.dock = dock
        self.profile = profile
        self.name = None       # user-chosen tab name
        self.title = ""        # title set by the program (OSC 0/2)
        self.cwd = ""
        self.unseen = False
        self.exited = False    # program ended but the tab was kept
        self.closing = False   # the user asked to close it
        self.start_dir = ""
        self.pending_link = None  # (path, line, col) waiting for the cwd reply
        self.screen = Screen()

    def label(self):
        if self.name:
            text = self.name
        elif option("tab_title", "profile") == "title" and self.title:
            text = self.title
        else:
            text = self.profile["name"]
        return text + " (exited)" if self.exited else text

    def send(self, op, **args):
        proc = _sidecar
        return not self.exited and proc is not None and proc.send(op=op, id=self.id, **args)


class Dock(object):
    """The terminal panel of one window: a tab strip plus the active grid."""

    def __init__(self, window):
        self.window = window
        self.sessions = []
        self.active = None
        self.size = (80, 24)
        self.theme = None
        self.region_keys = set()
        self.wheel_ok = True
        self.pad = 0
        self.homed = False
        self.wheel_acc = 0.0
        self.stuck = 0
        self.last_y = None
        self.view = self._make_view()
        self.phantoms = sublime.PhantomSet(self.view, "termdock_tabs")
        self.polling = False

    # -- view ---------------------------------------------------------------

    def _make_view(self):
        view = self.window.find_output_panel(PANEL)
        if view is None:
            view = self.window.create_output_panel(PANEL)
        prefs = view.settings()
        for key, value in {
            "termdock_view": True,
            "gutter": False,
            "line_numbers": False,
            "fold_buttons": False,
            "word_wrap": False,
            "scroll_past_end": True,
            "draw_white_space": "none",
            "draw_unicode_white_space": "none",
            "draw_indent_guides": False,
            "highlight_line": False,
            "match_brackets": False,
            "match_selection": False,
            "rulers": [],
            "spell_check": False,
            "auto_complete": False,
            "translate_tabs_to_spaces": False,
            "trim_trailing_white_space_on_save": "none",
            "detect_indentation": False,
            "margin": 4,
            "scroll_context_lines": 0,
            "mini_diff": False,
            "is_widget": False,
        }.items():
            prefs.set(key, value)
        view.set_read_only(True)
        self.apply_view_settings(view)
        return view

    def apply_view_settings(self, view=None):
        """Copy the look-and-feel options onto the panel (also on change)."""
        prefs = (view or self.view).settings()
        for key in ("font_face", "font_size", "line_padding_top", "line_padding_bottom", "caret_style"):
            value = option(key)
            if value not in (None, "", 0):
                prefs.set(key, value)
            else:
                prefs.erase(key)  # fall back to the editor's own setting
        prefs.set("block_caret", bool(option("block_caret", True)))
        prefs.set("margin", int(option("padding", 4)))
        self.pad = WHEEL_PAD_LINES if option("mouse_wheel_scroll", True) and self.wheel_ok else 0

    @property
    def header(self):
        """Lines above the grid: wheel padding plus the tab strip line."""
        return self.pad + 1

    def home(self):
        """Scroll the panel so the tab strip is its first visible line."""
        if self.pad:
            self.view.set_viewport_position((0, self.pad * self.view.line_height()), False)
        self.homed = True
        self.wheel_acc = 0.0

    def check_wheel(self):
        """Turn native scrolling of the panel into terminal scrollback.

        Sublime has no scroll event, so the panel is given room to scroll,
        watched, and snapped back; the distance moved becomes lines.
        """
        if not self.pad or not self.visible():
            return
        line = self.view.line_height()
        if line <= 0:
            return
        target = self.pad * line
        x, y = self.view.viewport_position()
        dy = y - target
        if abs(dy) < 0.5 and abs(x) < 0.5:
            self.stuck = 0
            return
        # If the panel is exactly where it was before the last snap-back,
        # the snap-back is not taking effect; stop rather than scroll forever.
        self.stuck = self.stuck + 1 if y == self.last_y else 0
        self.last_y = y
        if self.stuck >= 4:
            print("TermDock: mouse wheel scrolling disabled (panel will not hold its position)")
            self.wheel_ok = False
            self.refresh_theme()
            return
        self.view.set_viewport_position((0, target), False)
        if not self.homed or abs(dy) > target * 0.9:
            self.homed = True
            self.wheel_acc = 0.0
            return
        self.wheel_acc += -dy / line * float(option("wheel_speed", 1.0))
        lines = int(self.wheel_acc)
        if lines and self.active:
            self.wheel_acc -= lines
            self.active.send("scroll", delta=lines, wheel=True)

    def visible(self):
        return self.window.active_panel() == PANEL_ID

    def show(self, focus=True):
        self.window.run_command("show_panel", {"panel": PANEL_ID})
        if focus:
            self.window.focus_view(self.view)
        self._start_polling()
        self.homed = False
        # The panel has no size until it is laid out; measure once it is.
        sublime.set_timeout(self.check_size, 50)
        sublime.set_timeout(self.home, 50)

    def hide(self):
        self.window.run_command("hide_panel", {"panel": PANEL_ID})
        active = self.window.active_view()
        if active is not None:
            self.window.focus_view(active)

    def measure(self):
        width, height = self.view.viewport_extent()
        em, line = self.view.em_width(), self.view.line_height()
        if width <= 0 or height <= 0 or em <= 0 or line <= 0:
            return self.size
        cols = max(20, int(width / em) - 1)
        rows = max(3, int(height / line) - 1 - SLACK_LINES)
        return (cols, rows)

    def check_size(self):
        if not self.visible():
            return
        size = self.measure()
        if size != self.size:
            self.size = size
            for session in self.sessions:
                session.send("resize", cols=size[0], rows=size[1])

    def _start_polling(self):
        if self.polling:
            return
        self.polling = True

        state = {"n": 0}

        def tick():
            if not self.sessions or _docks.get(self.window.id()) is not self:
                self.polling = False
                return
            # Fast ticks watch the wheel; the size check runs at POLL_MS.
            interval = WHEEL_POLL_MS if self.pad else POLL_MS
            state["n"] += 1
            if state["n"] * interval >= POLL_MS:
                state["n"] = 0
                self.check_size()
            self.check_wheel()
            sublime.set_timeout(tick, interval)

        sublime.set_timeout(tick, POLL_MS)

    # -- sessions -----------------------------------------------------------

    def open(self, profile):
        proc = sidecar()
        if proc is None:
            return None
        self.show()
        self.size = self.measure()
        session = Session(self, profile)
        variables = self.window.extract_variables()
        cwd = profile.get("cwd")
        cwd = sublime.expand_variables(cwd, variables) if cwd else _start_dir(self.window)
        env = dict(option("env", {}, self.window) or {})
        env.update(profile.get("env") or {})
        env = {k: sublime.expand_variables(str(v), variables) for k, v in env.items()}
        session.start_dir = session.cwd = os.path.expanduser(cwd)
        _sessions[session.id] = session
        self.sessions.append(session)
        proc.send(
            op="spawn", id=session.id,
            cmd=[os.path.expanduser(profile["cmd"][0])] + list(profile["cmd"][1:]),
            env=env, cwd=os.path.expanduser(cwd),
            cols=self.size[0], rows=self.size[1],
            scrollback=int(option("scrollback_lines", 10000)),
        )
        self.activate(session)
        return session

    def activate(self, session):
        self.active = session
        session.unseen = False
        self.apply_theme()
        self.draw_tabs()
        self.paint(None)

    def cycle(self, step):
        if len(self.sessions) > 1 and self.active in self.sessions:
            index = (self.sessions.index(self.active) + step) % len(self.sessions)
            self.activate(self.sessions[index])

    def remove(self, session):
        _sessions.pop(session.id, None)
        if session not in self.sessions:
            return
        index = self.sessions.index(session)
        self.sessions.remove(session)
        if not self.sessions:
            self.active = None
            self.draw_tabs()
            self.paint(None)
            if self.visible() and option("hide_on_last_close", True):
                self.hide()
        elif self.active is session:
            self.activate(self.sessions[min(index, len(self.sessions) - 1)])
        else:
            self.draw_tabs()

    def close(self, session, confirm=True):
        if confirm and not session.exited and option("confirm_close", False):
            if not sublime.ok_cancel_dialog("Close terminal \"%s\"?" % session.label(), "Close"):
                return
        session.closing = True  # a killed shell exits non-zero; close the tab anyway
        if not session.send("kill"):
            self.remove(session)

    def close_all(self):
        for session in list(self.sessions):
            session.closing = True
            session.send("kill")
            self.remove(session)

    # -- theme --------------------------------------------------------------

    def apply_theme(self):
        name = "auto"
        if self.active is not None:
            name = self.active.profile.get("theme") or option("theme", "auto", self.window)
        else:
            name = option("theme", "auto", self.window)
        self.theme = theme_for(name, self.window, self.view)
        self._use_scheme(self.theme, 60)

    def _use_scheme(self, theme, tries):
        """Point the panel at the theme's generated scheme file.

        Sublime indexes new files in Packages/ asynchronously, and shows an
        error dialog if a view names a scheme it has not indexed yet. So wait
        until the resource is visible before using a freshly created file.
        """
        if self.theme is not theme:
            return  # superseded by a newer theme
        if self.view.settings().get("color_scheme") == theme.resource:
            return
        if theme.resource in sublime.find_resources(os.path.basename(theme.file)):
            self.view.settings().set("color_scheme", theme.resource)
        elif tries > 0:
            sublime.set_timeout(lambda: self._use_scheme(theme, tries - 1), 50)
        else:
            print("TermDock: colour scheme %s never appeared; using the default" % theme.resource)

    def refresh_theme(self):
        """Re-derive colours, e.g. after the editor's colour scheme changed."""
        self.apply_view_settings()
        self.apply_theme()
        self.draw_tabs()
        self.paint(None)

    # -- painting -----------------------------------------------------------

    def draw_tabs(self):
        parts = []
        for session in self.sessions:
            classes = "tab active" if session is self.active else "tab"
            label = html.escape(session.label()[:max(4, int(option("tab_max_length", 32)))])
            dot = '<span class="dot">●</span> ' if session.unseen else ""
            close = '<a class="x" href="close:%s">×</a>' % session.id if option("tab_close_button", True) else ""
            parts.append(
                '<span class="%s"><a class="name" href="switch:%s">%s%s</a>%s</span>'
                % (classes, session.id, dot, label, close)
            )
        parts.append('<a class="new" href="new">+</a><a class="new" href="menu">▾</a>')
        body = (
            '<body id="termdock-tabs"><style>'
            "body { margin: 0; padding: 0; }"
            "a { text-decoration: none; color: color(var(--foreground) alpha(0.6)); }"
            ".tab { padding: 1px 4px 1px 8px; margin-right: 4px; border-radius: 4px;"
            " background-color: color(var(--foreground) alpha(0.07)); }"
            ".tab.active { background-color: color(var(--accent) alpha(0.28)); }"
            ".tab.active a.name { color: var(--foreground); }"
            ".x { padding-left: 7px; color: color(var(--foreground) alpha(0.35)); }"
            ".dot { color: var(--accent); }"
            ".new { padding: 1px 6px; }"
            "</style>%s</body>" % "".join(parts)
        )
        self._apply([])  # make sure the tab strip's line exists
        at = self.view.text_point(self.pad, 0)
        self.phantoms.update([
            sublime.Phantom(sublime.Region(at, at), body, sublime.LAYOUT_INLINE, self.on_tab_click)
        ])

    def on_tab_click(self, href):
        action, _, sid = href.partition(":")
        session = next((s for s in self.sessions if s.id == sid), None)
        if action == "switch" and session:
            self.activate(session)
        elif action == "close" and session:
            self.close(session)
        elif action == "new":
            self.window.run_command("termdock_new", {"profile": "default"})
        elif action == "menu":
            # Open the shell picker after this click is done, and leave focus
            # alone: refocusing the panel would close the picker immediately.
            sublime.set_timeout(lambda: self.window.run_command("termdock_new"), 0)
            return
        self.window.focus_view(self.view)

    def paint(self, changed):
        """Draw the active session. changed is a list of row indexes, or None
        to redraw everything."""
        screen = self.active.screen if self.active else Screen()
        if changed is None:
            rows = [[y, text] for y, (text, _) in enumerate(screen.rows)]
        else:
            rows = [[y, screen.rows[y][0]] for y in changed if y < len(screen.rows)]
        self._apply(rows)
        self._paint_styles(screen)
        self.place_cursor()

    def _apply(self, rows):
        screen = self.active.screen if self.active else Screen()
        header = self.header
        rebuilt = self.view.settings().get("termdock_header") != header
        self.view.run_command("termdock_apply", {"rows": rows, "n": len(screen.rows), "header": header})
        if rebuilt:
            self.homed = False
            sublime.set_timeout(self.home, 0)

    def open_file(self, session, path, line, col):
        """Open a file named in terminal output, relative to the shell's
        directory, where the terminal started, or the project folders."""
        bases = [session.cwd, session.start_dir] + list(self.window.folders())
        found = links.resolve(path, bases)
        if not found:
            sublime.status_message("TermDock: no file %s" % path)
            return
        self.window.open_file("%s:%d:%d" % (found, line, col), sublime.ENCODED_POSITION)

    def _paint_styles(self, screen):
        view, theme = self.view, self.theme
        if theme is None:
            return
        bold_as_bright = bool(option("bold_as_bright", True))
        cache = {}
        fills, underlines, used = {}, {}, {}
        for y, (_, runs) in enumerate(screen.rows):
            if not runs:
                continue
            base = view.text_point(y + self.header, 0)
            for start, length, fg, bg, attrs in runs:
                key = (fg, bg, attrs)
                if key not in cache:
                    cache[key] = styles.resolve(fg, bg, attrs, theme.palette, bold_as_bright)
                style = cache[key]
                if style is None:
                    continue
                scope = style.scope()
                used[scope] = style
                region = sublime.Region(base + start, base + start + length)
                fills.setdefault(scope, []).append(region)
                if style.underline:
                    underlines.setdefault(scope, []).append(region)

        theme.ensure(used.values())
        keys = set()
        for scope, regions in fills.items():
            key = "td:" + scope
            keys.add(key)
            view.add_regions(key, regions, scope, "", sublime.DRAW_NO_OUTLINE | NO_UNDO)
        for scope, regions in underlines.items():
            key = "tdu:" + scope
            keys.add(key)
            view.add_regions(
                key, regions, scope, "",
                sublime.DRAW_NO_FILL | sublime.DRAW_NO_OUTLINE | sublime.DRAW_SOLID_UNDERLINE | NO_UNDO,
            )
        for stale in self.region_keys - keys:
            view.erase_regions(stale)
        self.region_keys = keys

    def place_cursor(self, force=False):
        """Put Sublime's caret on the terminal cursor, unless the user has a
        selection going (so copy still works)."""
        selection = self.view.sel()
        if not force and any(not region.empty() for region in selection):
            return
        selection.clear()
        cursor = self.active.screen.cursor if self.active else None
        if cursor is not None:
            point = self.view.text_point(cursor[1] + self.header, 0) + cursor[0]
            selection.add(sublime.Region(point, point))

    def show_dump(self, session, text):
        view = self.window.new_file()
        view.set_name("%s scrollback" % session.label())
        view.set_scratch(True)
        view.run_command("append", {"characters": text})
        view.show(view.size())


def dock_for(window, create=True):
    if window is None:
        return None
    dock = _docks.get(window.id())
    if dock is None and create:
        dock = _docks[window.id()] = Dock(window)
    return dock


def _active_session(view):
    dock = dock_for(view.window(), create=False)
    return dock.active if dock else None


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

class TermdockApplyCommand(sublime_plugin.TextCommand):
    """Internal: write changed rows into the panel."""

    def run(self, edit, rows, n, header=1):
        view = self.view
        view.set_read_only(False)
        try:
            if view.settings().get("termdock_header") != header:
                # layout changed (wheel padding on/off): start from scratch
                view.erase(edit, sublime.Region(0, view.size()))
                view.settings().set("termdock_header", header)
            want = n + header
            have = view.rowcol(view.size())[0] + 1
            if have < want:
                view.insert(edit, view.size(), "\n" * (want - have))
            elif have > want:
                end = view.line(view.text_point(want - 1, 0)).end()
                view.erase(edit, sublime.Region(end, view.size()))
            for y, text in rows:
                line = view.line(view.text_point(y + header, 0))
                if view.substr(line) != text:
                    view.replace(edit, line, text)
        finally:
            view.set_read_only(True)


class TermdockToggleCommand(sublime_plugin.WindowCommand):
    """Show/hide the dock, opening a terminal if there is none yet."""

    def run(self):
        dock = dock_for(self.window)
        if not dock.sessions:
            self.window.run_command("termdock_new", {"profile": "default"})
        elif dock.visible() and _panel_focus.get(self.window.id()):
            dock.hide()
        else:
            dock.show()


_panel_focus = {}  # window id -> True while the dock view has keyboard focus


class TermdockNewCommand(sublime_plugin.WindowCommand):
    """Open a new terminal tab. Without a profile, pick one from a list."""

    def run(self, profile=None):
        profiles = available_profiles()
        if not profiles:
            sublime.error_message("TermDock: none of the configured profiles are installed.")
            return
        if profile == "default":
            dock_for(self.window).open(default_profile(profiles, self.window))
            return
        if profile:
            match = [p for p in profiles if p["name"] == profile]
            if not match:
                sublime.error_message("TermDock: no usable profile named %r." % profile)
                return
            dock_for(self.window).open(match[0])
            return
        items = [[p["name"], " ".join(p["cmd"])] for p in profiles]
        self.window.show_quick_panel(
            items, lambda i: i >= 0 and dock_for(self.window).open(profiles[i])
        )


class TermdockCloseCommand(sublime_plugin.WindowCommand):
    def run(self):
        dock = dock_for(self.window, create=False)
        if dock and dock.active:
            dock.close(dock.active)


class TermdockCycleCommand(sublime_plugin.WindowCommand):
    def run(self, step=1):
        dock = dock_for(self.window, create=False)
        if dock:
            dock.cycle(step)


class TermdockRenameCommand(sublime_plugin.WindowCommand):
    def run(self):
        dock = dock_for(self.window, create=False)
        if not dock or not dock.active:
            return
        session = dock.active

        def done(name):
            session.name = name.strip() or None
            dock.draw_tabs()
            self.window.focus_view(dock.view)

        self.window.show_input_panel("Tab name:", session.label(), done, None, None)


class TermdockTextCommand(sublime_plugin.TextCommand):
    """Typed characters (bound to <character>) and literal text."""

    def run(self, edit, character=None, text=None):
        session = _active_session(self.view)
        if session:
            session.send("text", text=character if character is not None else (text or ""))
            session.dock.place_cursor(force=True)


class TermdockKeyCommand(sublime_plugin.TextCommand):
    def run(self, edit, key, mods=None):
        session = _active_session(self.view)
        if session:
            session.send("key", key=key, mods=mods or [])
            session.dock.place_cursor(force=True)


class TermdockPasteCommand(sublime_plugin.TextCommand):
    def run(self, edit):
        session = _active_session(self.view)
        if session:
            session.send("paste", text=sublime.get_clipboard())
            session.dock.place_cursor(force=True)


class TermdockScrollCommand(sublime_plugin.TextCommand):
    """Scroll the scrollback: pages (fraction of the grid), lines, or to an end."""

    def run(self, edit, pages=0, lines=0, to=None):
        session = _active_session(self.view)
        if not session:
            return
        if to == "bottom":
            session.send("scroll", to=0)
        elif to == "top":
            session.send("scroll", to=10 ** 9)
        else:
            delta = int(lines + pages * max(1, len(session.screen.rows) - 1))
            session.send("scroll", delta=delta)


class TermdockOpenScrollbackCommand(sublime_plugin.WindowCommand):
    """Copy the whole scrollback into a normal buffer (searchable, selectable)."""

    def run(self):
        dock = dock_for(self.window, create=False)
        if dock and dock.active:
            dock.active.send("dump")


class TermdockSendSelectionCommand(sublime_plugin.TextCommand):
    """Send the selection (or the current line) from an editor to the terminal."""

    def run(self, edit):
        window = self.view.window()
        dock = dock_for(window)
        if not dock.active:
            window.run_command("termdock_new", {"profile": "default"})
        chunks = []
        for region in self.view.sel():
            chunks.append(self.view.substr(region if not region.empty() else self.view.line(region)))
        text = "\n".join(chunks)
        if dock.active and text:
            dock.show(focus=False)
            dock.active.send("paste", text=text)
            dock.active.send("key", key="enter")


class TermdockNoopCommand(sublime_plugin.TextCommand):
    """Internal: swallows a click that was handled as a link."""

    def run(self, edit):
        pass


def _open_at(view, event):
    """Open the URL or file under a click. Returns True if there was one."""
    session = _active_session(view)
    if session is None:
        return False
    point = view.window_to_text((event["x"], event["y"]))
    line = view.line(point)
    target = links.target_at(view.substr(line), point - line.begin())
    if target is None:
        return False
    if target[0] == "url":
        webbrowser.open(target[1])
        return True
    # Ask the sidecar where the shell is now, then resolve the path there.
    session.pending_link = target[1:]
    if not session.send("cwd"):
        session.pending_link = None
        session.dock.open_file(session, *target[1:])
    return True


def _save_option(key, value):
    settings().set(key, value)
    sublime.save_settings(SETTINGS_FILE)


class TermdockSelectThemeCommand(sublime_plugin.WindowCommand):
    """Pick the terminal theme from a list, previewing as you move."""

    def run(self):
        names = ["auto"] + sorted((settings().get("themes") or {}).keys())
        original = settings().get("theme") or "auto"
        hints = {"auto": "Follow the Sublime colour scheme"}
        items = [[name, hints.get(name, "Fixed theme")] for name in names]

        def preview(index):
            if index >= 0:
                settings().set("theme", names[index])  # triggers a repaint

        def done(index):
            _save_option("theme", names[index] if index >= 0 else original)

        start = names.index(original) if original in names else 0
        self.window.show_quick_panel(items, done, 0, start, preview)


class TermdockSelectDefaultShellCommand(sublime_plugin.WindowCommand):
    """Pick which profile the toggle key and the + button open."""

    def run(self):
        profiles = available_profiles()
        if not profiles:
            sublime.error_message("TermDock: none of the configured profiles are installed.")
            return
        items = [[p["name"], " ".join(p["cmd"])] for p in profiles]

        def done(index):
            if index >= 0:
                current = settings().get("default_profile")
                if isinstance(current, dict):  # keep the other platforms' choices
                    current = dict(current)
                    current[sublime.platform()] = profiles[index]["name"]
                else:
                    current = profiles[index]["name"]
                _save_option("default_profile", current)

        self.window.show_quick_panel(items, done)


class TermdockListener(sublime_plugin.EventListener):
    def on_activated(self, view):
        window = view.window()
        if window is not None:
            _panel_focus[window.id()] = bool(view.settings().get("termdock_view"))

    def on_query_context(self, view, key, operator, operand, match_all):
        # Key bindings that send a key to the terminal carry this context, so
        # "passthrough_keys" can hand individual keys back to Sublime.
        if key == "termdock.sends":
            return operand not in (option("passthrough_keys", []) or [])
        return None

    def on_text_command(self, view, name, args):
        # cmd+click (ctrl+click on Windows/Linux) arrives as an additive
        # drag_select; in the terminal it opens the link or file under it.
        if name != "drag_select" or not args or not args.get("additive"):
            return None
        if not view.settings().get("termdock_view") or not option("open_links", True):
            return None
        event = args.get("event")
        if event and _open_at(view, event):
            return ("termdock_noop", {})
        return None

    def on_selection_modified_async(self, view):
        if not view.settings().get("termdock_view") or not option("copy_on_select", False):
            return
        text = "\n".join(view.substr(r) for r in view.sel() if not r.empty())
        if text:
            sublime.set_clipboard(text)

    def on_pre_close_window(self, window):
        dock = _docks.pop(window.id(), None)
        _panel_focus.pop(window.id(), None)
        if dock:
            dock.close_all()


# --------------------------------------------------------------------------
# plugin lifecycle
# --------------------------------------------------------------------------

def _on_settings_change():
    for dock in list(_docks.values()):
        dock.refresh_theme()


def plugin_loaded():
    settings().add_on_change("termdock", _on_settings_change)
    # Follow the editor: re-derive the "auto" palette when the scheme changes.
    sublime.load_settings(PREFS_FILE).add_on_change("termdock", _on_settings_change)


def plugin_unloaded():
    global _sidecar
    settings().clear_on_change("termdock")
    sublime.load_settings(PREFS_FILE).clear_on_change("termdock")
    for dock in list(_docks.values()):
        dock.close_all()
    _docks.clear()
    if _sidecar is not None:
        _sidecar.stop()
        _sidecar = None
