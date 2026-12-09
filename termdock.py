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
import subprocess
import tempfile
import time

import sublime
import sublime_plugin

import webbrowser

from .termdock_lib import agents, links, styles
from .termdock_lib.client import PROTOCOL, Screen, Sidecar, SocketSidecar

PANEL = "termdock"
PANEL_ID = "output." + PANEL
SETTINGS_FILE = "TermDock.sublime-settings"
PREFS_FILE = "Preferences.sublime-settings"
# The panel buffer is: the history lines, the tab strip line, then the live
# screen rows. Sublime scrolls it natively.
FIRST_HISTORY_LINE = 0
# History regions are grouped in blocks of this many lines so that adding
# output only touches the newest block's region lists.
HISTORY_BLOCK = 256
# While a full-screen program runs, the wheel is polled this often.
WHEEL_POLL_MS = 30
CARET_RESTORE_DELAY_MS = 350
# After a click, leave the caret where the mouse put it this long (seconds),
# so output arriving before the drag gets going cannot snap it back to the
# terminal cursor and move the anchor of the selection. (Once the selection
# is non-empty it is left alone anyway.)
POINTER_HOLD_S = 1.0

# Extra lines of headroom so the tab strip phantom never forces a scroll.
SLACK_LINES = 1
POLL_MS = 150

_sidecar = None
_docks = {}         # window id -> Dock
_sessions = {}      # session id -> Session
_themes = {}        # theme name -> Theme
_ids = itertools.count(1)
# Window setting that remembers a window's tabs, so they can be picked up
# again after a plugin reload (window settings outlive the plugin module).
STATE_KEY = "termdock_state"

NO_UNDO = getattr(sublime, "NO_UNDO", 0)
# Hyperlinks (OSC 8) are marked with a dotted underline in the text colour.
LINK_SCOPE = "termdock.link"
LINK_FLAGS = (sublime.DRAW_NO_FILL | sublime.DRAW_NO_OUTLINE
              | getattr(sublime, "DRAW_STIPPLED_UNDERLINE", 0) | NO_UNDO)
# Sublime's mouse buttons (as in .sublime-mousemap) -> terminal buttons.
MOUSE_BUTTONS = {1: "left", 2: "right", 3: "middle"}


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
    names = ("termdockd-%s-%s%s" % (goos, goarch, exe), "termdockd" + exe)
    package_dir = os.path.dirname(os.path.abspath(__file__))
    # A development checkout can hold both a stale release build
    # (termdockd-<os>-<arch>, from "make dist") and a fresh "make build"
    # (termdockd): run whichever is newest, so new sidecar features show up.
    found = [os.path.join(package_dir, "bin", name) for name in names]
    found = [path for path in found if os.path.isfile(path)]
    if found:
        return _ensure_executable(max(found, key=os.path.getmtime))
    if package_dir.endswith(".sublime-package"):
        extracted = _extract_from_package(package_dir, names)
        if extracted:
            return extracted
    return shutil.which("termdockd")


def _ensure_executable(path):
    """Package Control unzips with Python's zipfile, which drops the exec bit."""
    if os.name != "nt" and not os.access(path, os.X_OK):
        try:
            os.chmod(path, os.stat(path).st_mode | 0o755)
        except OSError:
            pass
    return path


def _extract_from_package(archive, names):
    """When installed as a zipped .sublime-package, copy the sidecar to the cache."""
    import zipfile
    try:
        with zipfile.ZipFile(archive) as zf:
            for name in names:
                try:
                    info = zf.getinfo("bin/" + name)
                except KeyError:
                    continue
                stamp = "%d-%d" % (info.file_size, info.CRC)
                dest_dir = os.path.join(sublime.cache_path(), "TermDock", stamp)
                dest = os.path.join(dest_dir, name)
                if not os.path.isfile(dest):
                    os.makedirs(dest_dir, exist_ok=True)
                    tmp = dest + ".tmp"
                    with zf.open(info) as src, open(tmp, "wb") as out:
                        shutil.copyfileobj(src, out)
                    os.replace(tmp, dest)
                return _ensure_executable(dest)
    except (OSError, zipfile.BadZipFile):
        pass
    return None


def sidecar():
    """Return the running sidecar, starting it on first use (None on failure)."""
    global _sidecar
    if _sidecar is not None and _sidecar.alive():
        return _sidecar
    path = _sidecar_path()
    if not path:
        sublime.error_message(
            "TermDock: the termdockd sidecar for %s-%s was not found.\n\n"
            "Package Control installs include it, but only from the release packages: add "
            "https://raw.githubusercontent.com/Ahbrown41/sublime-termdock/main/repository.json "
            "as the repository (not the plain GitHub URL) and reinstall. From a git checkout, "
            "build it with `make build` in the TermDock package folder (needs Go), or set "
            "\"sidecar_path\" in the TermDock settings." % (sublime.platform(), sublime.arch())
        )
        return None
    if _survives_reload():
        proc = _socket_sidecar(path, _new_socket_path())
    else:
        proc = Sidecar(path, *_sidecar_callbacks())
    try:
        proc.start()
    except OSError as exc:
        sublime.error_message("TermDock: could not start %s\n\n%s" % (path, exc))
        return None
    _sidecar = proc
    return proc


def _sidecar_callbacks():
    def on_event(event):
        sublime.set_timeout(lambda: _dispatch(event), 0)

    def on_exit():
        sublime.set_timeout(_sidecar_gone, 0)
    return on_event, on_exit


def _socket_sidecar(path, socket_path):
    return SocketSidecar(path, socket_path, *_sidecar_callbacks(),
                         grace=float(option("reattach_seconds", 60)))


def _survives_reload():
    """Terminals outlive a plugin reload when the sidecar serves a Unix
    socket (not on Windows, where Sublime's Python has no AF_UNIX)."""
    try:
        seconds = float(option("reattach_seconds", 60))
    except (TypeError, ValueError):
        seconds = 0
    return os.name != "nt" and seconds > 0


def _new_socket_path():
    """A fresh socket path for a new sidecar. Unix socket paths are limited
    to about 104 bytes, so fall back to the temp folder if the cache is deep."""
    name = "termdockd-%d-%s.sock" % (os.getpid(), os.urandom(3).hex())
    folder = os.path.join(sublime.cache_path(), "TermDock")
    if len(os.path.join(folder, name)) > 100:
        # a private (0700), unpredictable folder: a shared temp folder must
        # not let another user plant the socket first
        folder = tempfile.mkdtemp(prefix="termdock-")
    return os.path.join(folder, name)


def _sidecar_gone():
    for session in list(_sessions.values()):
        session.dock.remove(session)


def _check_protocol(event):
    """The sidecar's hello: refuse one that speaks another protocol version
    (a stale build, or one left running from before an upgrade)."""
    global _sidecar
    got = event.get("protocol")
    if got == PROTOCOL:
        return
    proc, _sidecar = _sidecar, None
    for session in list(_sessions.values()):
        session.dock.remove(session)
    if proc is not None:
        proc.stop()
    sublime.error_message(
        "TermDock: the termdockd sidecar (version %s) speaks protocol %s, but this "
        "plugin needs protocol %s.\n\nFrom a git checkout run `make build` in the "
        "TermDock package folder; otherwise reinstall TermDock."
        % (event.get("version", "?"), got if got is not None else "1", PROTOCOL))


def _dispatch(event):
    session = _sessions.get(event.get("id"))
    kind = event.get("ev")
    if kind == "hello":
        _check_protocol(event)
        return
    if kind == "sessions":
        _reconcile(event.get("sessions") or [])
        return
    if kind == "error":
        print("TermDock:", event.get("msg"))
        sublime.status_message("TermDock: %s" % event.get("msg"))
        return
    if session is None:
        return
    dock = session.dock
    if kind == "frame":
        if session.forget_after_frame:
            # the final screen of a program that ended while TermDock was
            # reloading: show it, then let the sidecar forget the session
            session.forget_after_frame = False
            _sessions.pop(session.id, None)
        delta = session.screen.apply(event)
        if dock.active is session:
            dock.paint(delta)
        elif (event.get("rows") or event.get("hist")) and not session.unseen:
            session.unseen = True
            dock.draw_tabs()
    elif kind == "image":
        session.screen.add_picture(event)
    elif kind == "title":
        session.title = event.get("title") or ""
        dock.draw_tabs()
        dock.save()
    elif kind == "cwd":
        session.cwd = links.cwd_path(event.get("cwd")) or session.cwd
        if event.get("asked") and session.pending_link:
            target, session.pending_link = session.pending_link, None
            dock.open_file(session, *target)
    elif kind == "bell":
        mode = option("bell", "status")
        if mode != "none":
            _attend(session, "", "", desktop=mode == "desktop")
    elif kind == "notify":
        mode = option("notifications", "desktop")
        if mode != "none":
            _attend(session, event.get("title") or "", event.get("body") or "",
                    desktop=mode == "desktop")
    elif kind == "exit":
        _session_exited(session, event.get("code", 0))
    elif kind == "dump":
        dock.show_dump(session, event.get("text", ""))


def _session_exited(session, code, keep_events=False):
    """A session's program ended: keep its tab (so the output can be read)
    or close it, as close_on_exit says. Builds always keep theirs."""
    dock = session.dock
    session.exit_code = code
    if session.exec_info is not None and not session.closing:
        session.exited = True
        if not keep_events:
            _sessions.pop(session.id, None)
        message = ("%s finished" % session.base_label() if code == 0
                   else "%s failed with exit code %s" % (session.base_label(), code))
        sublime.status_message("TermDock: " + message)
        if not dock.looking_at(session):
            session.attention = message
        dock.draw_tabs()
        dock.update_live_hint()
        if dock.active is session:
            dock.place_cursor()
        dock.save()
        return
    if code:
        sublime.status_message("TermDock: %s exited with code %s" % (session.label(), code))
    keep = option("close_on_exit", "always")
    if not session.closing and (keep == "never" or (keep == "success" and code)):
        if not keep_events:
            _sessions.pop(session.id, None)
        session.exited = True
        dock.draw_tabs()
        if dock.active is session:
            dock.place_cursor()
        dock.save()
    else:
        dock.remove(session)


# --------------------------------------------------------------------------
# surviving a plugin reload
# --------------------------------------------------------------------------

def _restore():
    """After a plugin reload, reconnect to the sidecar that kept the
    terminals running and rebuild each window's tabs. After a Sublime restart
    (another plugin host) the old sidecar's programs are shut down instead."""
    global _sidecar, _ids
    saved = []
    for window in sublime.windows():
        state = window.settings().get(STATE_KEY)
        if isinstance(state, dict) and state.get("tabs"):
            saved.append((window, state))
        window.settings().erase(STATE_KEY)
    if not saved:
        return
    ours = [(w, st) for w, st in saved if st.get("pid") == os.getpid() and st.get("sock")]
    stale = set(st.get("sock") for _, st in saved if st.get("sock")) - set(st["sock"] for _, st in ours)
    for socket_path in stale:
        _shutdown_sidecar_at(socket_path)
    if not ours:
        return
    path = _sidecar_path()
    proc = _socket_sidecar(path, ours[0][1]["sock"]) if path else None
    if proc is None or not _survives_reload() or not proc.connect():
        if proc is not None:
            _shutdown_sidecar_at(ours[0][1]["sock"])
        return
    _sidecar = proc
    highest = 0
    for window, state in ours:
        for tab in dock_for(window).adopt(state):
            match = re.match(r"s(\d+)$", tab.id)
            highest = max(highest, int(match.group(1)) if match else 0)
    _ids = itertools.count(highest + 1)
    proc.send(op="list")


def _shutdown_sidecar_at(socket_path):
    """Stop a sidecar this plugin host no longer owns."""
    proc = SocketSidecar(None, socket_path, lambda event: None)
    if proc.connect():
        proc.stop()


def _reconcile(listed):
    """The sidecar's sessions after a reconnect: refresh the screens of the
    tabs that were restored, drop tabs whose program is gone, and stop
    programs no tab claims."""
    alive = {item.get("id"): item for item in listed}
    pending = [s for s in _sessions.values() if s.reattaching]
    for session in pending:
        session.reattaching = False
        item = alive.pop(session.id, None)
        if item is None:
            session.dock.remove(session)
            continue
        session.send("refresh")
        if item.get("exited"):
            session.send("kill")   # forgets the ended session
            session.forget_after_frame = True
            _session_exited(session, item.get("code", 0), keep_events=True)
    for sid in alive:
        if _sidecar is not None:
            _sidecar.send(op="kill", id=sid)
    for dock in set(s.dock for s in pending):
        dock.size = (0, 0)   # force a resize to the panel as it is now
        dock.check_size()
        dock.draw_tabs()
        dock.save()


def _attend(session, title, body, desktop):
    """A program rang the bell or sent a notification (an agent CLI saying
    its turn is done or it needs input). Unless the user is looking at that
    terminal, mark its tab until they do, and tell them."""
    dock = session.dock
    if dock.looking_at(session):
        return
    message = body or title
    session.attention = message or "bell"
    dock.draw_tabs()
    dock.update_live_hint()
    if message:
        sublime.status_message("TermDock: %s: %s" % (session.label(), message))
    else:
        sublime.status_message("TermDock: bell (%s)" % session.label())
    if desktop:
        heading = title if title and body else session.label()
        _desktop_notify("%s (TermDock)" % heading, body or "Needs your attention")


_WINDOWS_TOAST = (
    "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime] | Out-Null;"
    "$m=[Windows.UI.Notifications.ToastNotificationManager];"
    "$x=$m::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
    "$t=$x.GetElementsByTagName('text');"
    "$t.Item(0).AppendChild($x.CreateTextNode($env:TERMDOCK_TITLE)) | Out-Null;"
    "$t.Item(1).AppendChild($x.CreateTextNode($env:TERMDOCK_BODY)) | Out-Null;"
    "$m::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')"
    ".Show([Windows.UI.Notifications.ToastNotification]::new($x))"
)


def _desktop_notify(title, body):
    """Show an OS notification without blocking Sublime. Text is passed as
    arguments or environment variables, never spliced into a script."""
    platform = sublime.platform()
    env, flags = None, 0
    if platform == "osx":
        cmd = ["osascript", "-e", "on run argv",
               "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
               "-e", "end run", title, body]
    elif platform == "windows":
        cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_TOAST]
        env = dict(os.environ, TERMDOCK_TITLE=title, TERMDOCK_BODY=body)
        flags = 0x08000000  # CREATE_NO_WINDOW
    elif shutil.which("notify-send"):
        cmd = ["notify-send", "--app-name=Sublime Text", title, body]
    else:
        return

    def run():
        try:
            subprocess.run(cmd, env=env, creationflags=flags, timeout=15,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass

    sublime.set_timeout_async(run, 0)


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


def _panel_tint():
    """The active UI theme's color_scheme_tint for output panels, or None."""
    name = sublime.load_settings("Preferences.sublime-settings").get("theme")
    if not isinstance(name, str) or name == "auto":
        return None
    for resource in sublime.find_resources(os.path.basename(name)):
        try:
            rules = sublime.decode_value(sublime.load_resource(resource))
        except (ValueError, OSError):
            continue
        for rule in rules if isinstance(rules, list) else []:
            if (isinstance(rule, dict) and rule.get("class") == "text_output_control"
                    and not rule.get("settings") and rule.get("color_scheme_tint")):
                return rule["color_scheme_tint"]
    return None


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
        styles.apply_tint(palette, _panel_tint())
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
    def __init__(self, dock, profile, sid=None):
        self.id = sid or "s%d" % next(_ids)
        self.dock = dock
        self.profile = profile
        self.name = None       # user-chosen tab name
        self.title = ""        # title set by the program (OSC 0/2)
        self.cwd = ""
        self.unseen = False
        self.attention = None  # message from a bell/notification not yet seen
        self.focused = False   # last focus state sent to the program
        self.exited = False    # program ended but the tab was kept
        self.closing = False   # the user asked to close it
        self.start_dir = ""
        self.pending_link = None  # (path, line, col) waiting for the cwd reply
        self.tag = None        # name other plugins and builds address the tab by
        self.exec_info = None  # for builds: {"file_regex", "line_regex", "base_dir"}
        self.exit_code = None
        self.reattaching = False        # restored after a reload, not yet confirmed
        self.forget_after_frame = False
        self.screen = Screen(max_history=max(100, int(option("scrollback_lines", 10000))))

    def base_label(self):
        if self.name:
            return self.name
        if option("tab_title", "profile") == "title" and self.title:
            return self.title
        return self.profile["name"]

    def label(self):
        text = self.base_label()
        if not self.exited:
            return text
        if self.exec_info is not None:
            return text + (" \u2713" if self.exit_code == 0 else " \u2717 %s" % self.exit_code)
        return text + " (exited)"

    def state(self):
        """What a plugin reload needs to rebuild this tab."""
        return {
            "id": self.id, "profile": self.profile, "name": self.name, "title": self.title,
            "cwd": self.cwd, "start_dir": self.start_dir, "tag": self.tag,
            "exec": self.exec_info, "exited": self.exited, "code": self.exit_code,
        }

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
        self.history_lines = 0     # history lines currently in the buffer
        self.history_keys = {}     # block number -> region keys used by it
        self.following = True      # viewport sticks to the live screen
        self.wheel_acc = 0.0
        self.last_y = None
        self.still = 0
        self.live_hint = None      # (line, content) of the "back to live" annotation
        self.focused = False       # the dock view has keyboard focus
        self.restoring = False
        self.restore_token = 0
        self.pointer_until = 0.0   # time until which the mouse owns the caret
        self.view = self._make_view()
        # The panel outlives a plugin reload and a new PhantomSet does not know
        # the old one's phantoms, so drop them or the strip would be drawn twice.
        self.view.erase_phantoms("termdock_tabs")
        self.phantoms = sublime.PhantomSet(self.view, "termdock_tabs")
        self.view.erase_phantoms("termdock_images")
        self.image_phantoms = sublime.PhantomSet(self.view, "termdock_images")
        self.image_key = ()      # what the image phantoms were last built from
        self.image_html = {}     # (picture id, width, height) -> phantom body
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

    # -- scrolling ----------------------------------------------------------

    @property
    def strip_line(self):
        """Buffer line that holds the tab strip (just above the live screen)."""
        return FIRST_HISTORY_LINE + self.history_lines

    def home_y(self):
        """Viewport position that puts the tab strip at the top of the panel."""
        return self.view.text_to_layout(self.view.text_point(self.strip_line, 0))[1]

    def follow(self):
        """Jump to the live screen and stay there as output arrives."""
        self.following = True
        self.wheel_acc = 0.0
        self.view.set_viewport_position((0, self.home_y()), False)
        self.update_live_hint()

    def note_viewport(self):
        """Notice the user scrolling away from the live screen (so new output
        stops pulling the view back) and scrolling back down to it."""
        if not self.visible():
            return
        line = self.view.line_height()
        y = self.view.viewport_position()[1]
        home = self.home_y()
        alt = bool(self.active and self.active.screen.alt)
        if alt:
            # Full-screen program: there is no history to show. Hold the view
            # on the screen and hand wheel movement to the program as arrows.
            if abs(y - home) >= 0.5 and line > 0:
                self.view.set_viewport_position((0, home), False)
                self.wheel_acc += (home - y) / line * float(option("wheel_speed", 1.0))
                lines = int(self.wheel_acc)
                if lines:
                    self.wheel_acc -= lines
                    self.active.send("wheel", delta=lines)
            self.following = True
            self.update_live_hint()
            return
        if y > home + line * 0.25:
            # Past the bottom: there is nothing below the live screen, so
            # never let the tab strip scroll away upwards. Snap back at once.
            self.still = 0
            self.follow()
            return
        if self.following:
            if y < home - line * 0.5:
                self.following = False     # scrolled up into the history
        self.still = self.still + 1 if y == self.last_y else 0
        self.last_y = y
        if self.still >= 2 and y != home and y > home - line * 0.5:
            # came to rest at (or past) the bottom: snap onto the live screen
            self.follow()
        self.update_live_hint()

    def update_live_hint(self):
        """While scrolled back through the history the tab strip is out of
        sight: pin a small annotation to the top visible line instead, with
        the tab name and a way back to the live screen."""
        view = self.view
        top = None
        if not self.following and self.active and not self.active.screen.alt:
            y = view.viewport_position()[1]
            if self.home_y() + view.line_height() > y + view.viewport_extent()[1]:
                # the strip is below the bottom of the panel: out of sight
                top = view.rowcol(view.layout_to_text((0, y + view.line_height() * 0.5)))[0]
        if top is None:
            if self.live_hint is not None:
                view.erase_regions("tdlive")
                self.live_hint = None
            return
        index = self.sessions.index(self.active) + 1 if self.active in self.sessions else 0
        tabs = ""
        if len(self.sessions) > 1:
            tabs = ('<a href="prev">‹</a> %d/%d <a href="next">›</a> '
                    % (index, len(self.sessions)))
        content = (
            '<body id="termdock-live"><style>'
            "a { text-decoration: none; }"
            ".name { color: var(--foreground); }"
            ".alert { color: var(--orangish); }"
            "</style>%s%s<span class=\"name\">%s</span> · <a href=\"live\">↓ live</a></body>"
            % ('<span class="alert">●</span> ' if any(s.attention for s in self.sessions) else "",
               tabs, html.escape(self.active.label()[:max(4, int(option("tab_max_length", 32)))]))
        )
        if self.live_hint == (top, content):
            return
        self.live_hint = (top, content)
        point = view.text_point(top, 0)
        view.add_regions(
            "tdlive", [sublime.Region(point, point)], "termdock.live", "",
            sublime.DRAW_NO_FILL | sublime.DRAW_NO_OUTLINE | NO_UNDO,
            annotations=[content], on_navigate=self.on_live_hint_click,
        )

    def on_live_hint_click(self, href):
        if href == "live":
            self.follow()
            self.update_live_hint()
        elif href in ("prev", "next"):
            self.cycle(-1 if href == "prev" else 1)
        self.focus()

    def visible(self):
        return self.window.active_panel() == PANEL_ID

    def looking_at(self, session):
        """True while the user has this session's terminal in front of them."""
        return session is self.active and self.focused and self.visible()

    def set_focused(self, focused):
        """The dock view gained or lost keyboard focus."""
        self.focused = focused
        _panel_focus[self.window.id()] = focused
        if focused and self.active is not None and self.active.attention:
            self.active.attention = None
            self.draw_tabs()
            self.update_live_hint()
        self._send_focus()

    def focus(self):
        if self.visible():
            self.window.focus_view(self.view)
            self.set_focused(True)

    def _send_focus(self):
        # Programs that ask for focus events (mode 1004) learn when their
        # terminal is in front of the user; agents use it to decide whether
        # to notify.
        for session in self.sessions:
            want = session is self.active and self.focused
            if session.focused != want and session.send("focus", focused=want):
                session.focused = want

    def show(self, focus=True):
        self.window.run_command("show_panel", {"panel": PANEL_ID})
        if focus:
            self.focus()
        self._start_polling()
        self.place_cursor()
        # The panel has no size until it is laid out; measure once it is.
        sublime.set_timeout(self.check_size, 50)
        sublime.set_timeout(self.follow, 50)

    def hide(self):
        self.set_focused(False)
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

        state = {"elapsed": 0}

        def tick():
            if not self.sessions or _docks.get(self.window.id()) is not self:
                self.polling = False
                return
            # Poll faster while a full-screen program wants the wheel.
            alt = bool(self.active and self.active.screen.alt)
            interval = WHEEL_POLL_MS if alt else POLL_MS
            try:
                state["elapsed"] += interval
                if state["elapsed"] >= POLL_MS:
                    state["elapsed"] = 0
                    self.check_size()
                self.note_viewport()
            except Exception:
                # Keep polling: if this loop died, resizing and snapping
                # back to the live screen would stop for good.
                import traceback
                print("TermDock: error while polling the panel")
                traceback.print_exc()
            finally:
                sublime.set_timeout(tick, interval)

        sublime.set_timeout(tick, POLL_MS)

    # -- sessions -----------------------------------------------------------

    def open(self, profile, cwd=None, env=None, name=None, tag=None, focus=True,
             replace=None, exec_info=None):
        """Start profile's command in a new tab (in place of replace, if
        given). cwd and env add to or override the profile's."""
        proc = sidecar()
        if proc is None:
            return None
        self.show(focus=focus)
        self.size = self.measure()
        session = Session(self, profile)
        session.name, session.tag, session.exec_info = name, tag, exec_info
        variables = self.window.extract_variables()
        if not cwd:
            cwd = profile.get("cwd")
            cwd = sublime.expand_variables(cwd, variables) if cwd else _start_dir(self.window)
        merged = dict(option("env", {}, self.window) or {})
        merged.update(profile.get("env") or {})
        merged = {k: sublime.expand_variables(str(v), variables) for k, v in merged.items()}
        merged.update(env or {})
        cwd = os.path.expanduser(cwd)
        session.start_dir = session.cwd = cwd
        _sessions[session.id] = session
        if replace is not None and replace in self.sessions:
            self.sessions.insert(self.sessions.index(replace), session)
            replace.closing = True
            replace.send("kill")
            _sessions.pop(replace.id, None)
            self.sessions.remove(replace)
        else:
            self.sessions.append(session)
        proc.send(
            op="spawn", id=session.id,
            cmd=[os.path.expanduser(profile["cmd"][0])] + list(profile["cmd"][1:]),
            env=merged, cwd=cwd,
            cols=self.size[0], rows=self.size[1],
            scrollback=int(option("scrollback_lines", 10000)),
        )
        self.activate(session)
        return session

    def find(self, tag):
        """The tab with this tag, preferring one whose program still runs."""
        tagged = [s for s in self.sessions if tag and s.tag == tag]
        return next((s for s in tagged if not s.exited), tagged[0] if tagged else None)

    def save(self):
        """Remember this window's tabs (in a window setting, which outlives a
        plugin reload) so they can be reattached after one."""
        settings = self.window.settings()
        if not isinstance(_sidecar, SocketSidecar) or not self.sessions:
            settings.erase(STATE_KEY)
            return
        settings.set(STATE_KEY, {
            "pid": os.getpid(),
            "sock": _sidecar.socket_path,
            "active": self.active.id if self.active else None,
            "tabs": [session.state() for session in self.sessions],
        })

    def adopt(self, state):
        """Rebuild tabs saved by save() before a reload. Their screens are
        filled in once the sidecar confirms the sessions (see _reconcile)."""
        adopted = []
        for tab in state.get("tabs") or []:
            if not isinstance(tab, dict) or not tab.get("id") or not tab.get("profile"):
                continue
            if tab.get("exited"):
                continue   # ended before the reload: the sidecar has nothing left to show
            session = Session(self, tab["profile"], sid=tab["id"])
            session.name, session.title = tab.get("name"), tab.get("title") or ""
            session.cwd, session.start_dir = tab.get("cwd") or "", tab.get("start_dir") or ""
            session.tag, session.exec_info = tab.get("tag"), tab.get("exec")
            session.reattaching = True
            _sessions[session.id] = session
            self.sessions.append(session)
            adopted.append(session)
        if self.sessions:
            active = next((s for s in self.sessions if s.id == state.get("active")), self.sessions[0])
            self.activate(active)
            if self.visible():
                self._start_polling()
        return adopted

    def activate(self, session):
        self.active = session
        session.unseen = False
        session.attention = None
        self._send_focus()
        self.apply_theme()
        self._use_result_regex(session)
        self.draw_tabs()
        self.paint(None)
        self.save()

    def _use_result_regex(self, session):
        """A build's file_regex / line_regex go on the panel while its tab
        is shown, so Sublime's next/previous result (F4) can jump to errors."""
        prefs = self.view.settings()
        info = session.exec_info or {}
        for key, value in (("result_file_regex", info.get("file_regex")),
                           ("result_line_regex", info.get("line_regex")),
                           ("result_base_dir", info.get("base_dir"))):
            if value:
                prefs.set(key, value)
            else:
                prefs.erase(key)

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
        self.save()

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
        self.paint(None)
        self.draw_tabs()

    # -- painting -----------------------------------------------------------

    def draw_tabs(self):
        parts = []
        for session in self.sessions:
            classes = "tab active" if session is self.active else "tab"
            label = html.escape(session.label()[:max(4, int(option("tab_max_length", 32)))])
            if session.attention:
                dot = '<span class="alert">●</span> '
            elif session.unseen:
                dot = '<span class="dot">●</span> '
            else:
                dot = ""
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
            ".alert { color: var(--orangish); }"
            ".new { padding: 1px 6px; }"
            "</style>%s</body>" % "".join(parts)
        )
        if self.view.size() == 0:
            self.paint(None)  # lay the buffer out so the strip has a line
        # The strip's line holds one space and the phantom sits after it, so
        # text inserted at the start of the line (new history) always pushes
        # the phantom down with it.
        at = self.view.text_point(self.strip_line, 0) + 1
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
        self.focus()

    def paint(self, delta):
        """Draw the active session. delta says what a frame changed; None
        (or a reset) rebuilds the whole buffer."""
        view = self.view
        screen = self.active.screen if self.active else Screen()
        full = delta is None or delta.reset
        if not full:
            # catch the user scrolling away before this output moves the view
            self.note_viewport()

        if full:
            history = list(screen.history)
            rows = [[y, text] for y, (text, _) in enumerate(screen.rows)]
            trimmed, before = 0, 0
        else:
            history = delta.history
            trimmed = min(delta.trimmed, self.history_lines + len(history))
            before = self.history_lines
            changed = range(len(screen.rows)) if delta.rows is None else delta.rows
            rows = [[y, screen.rows[y][0]] for y in changed if y < len(screen.rows)]

        # The caret sits at the terminal cursor even past trailing blanks, so
        # that row must be at least that wide.
        cursor = screen.cursor
        if cursor is not None and cursor[1] < len(screen.rows):
            text = screen.rows[cursor[1]][0]
            if len(text) < cursor[0]:
                rows = [row for row in rows if row[0] != cursor[1]]
                rows.append([cursor[1], text.ljust(cursor[0])])

        y_before = view.viewport_position()[1]
        view.run_command("termdock_apply", {
            "reset": full,
            "history_lines": before,
            "history": [text for text, _ in history],
            "trim": trimmed,
            "rows": rows,
            "n": len(screen.rows),
        })
        self.history_lines = before + len(history) - trimmed
        if full:
            for keys in self.history_keys.values():
                for key in keys:
                    view.erase_regions(key)
            self.history_keys = {}
            first_abs = screen.history_base
        else:
            first_abs = screen.history_base + len(screen.history) - len(history)
        self._paint_history(screen, history, first_abs)
        if trimmed:
            self._forget_history_before(screen.history_base)
        self._paint_styles(screen)
        self._paint_images(screen)
        self.place_cursor()

        if full or self.following:
            self.follow()
        elif trimmed:
            # lines vanished above the view: keep what the user is reading still
            shift = trimmed * view.line_height()
            view.set_viewport_position((0, max(0, y_before - shift)), False)
        if full:
            self.draw_tabs()

    def _styles_for(self, runs, cache):
        """Resolve a line's runs to (start, length, Style) for the theme."""
        bold_as_bright = bool(option("bold_as_bright", True))
        out = []
        for start, length, fg, bg, attrs in runs:
            key = (fg, bg, attrs)
            if key not in cache:
                cache[key] = styles.resolve(fg, bg, attrs, self.theme.palette, bold_as_bright)
            if cache[key] is not None:
                out.append((start, length, cache[key]))
        return out

    def _add_regions(self, prefix, fills, underlines, merge=False):
        """Add fill and underline regions per scope; returns the keys used."""
        view, keys = self.view, set()
        for kind, groups, flags in (
            ("", fills, sublime.DRAW_NO_OUTLINE | NO_UNDO),
            ("u", underlines,
             sublime.DRAW_NO_FILL | sublime.DRAW_NO_OUTLINE | sublime.DRAW_SOLID_UNDERLINE | NO_UNDO),
        ):
            for scope, regions in groups.items():
                key = "%s%s:%s" % (prefix, kind, scope)
                keys.add(key)
                if merge:
                    regions = view.get_regions(key) + regions
                view.add_regions(key, regions, scope, "", flags)
        return keys

    def _paint_history(self, screen, lines, first_abs):
        """Colour newly added history lines. They never change afterwards, so
        their regions are added once, grouped into blocks of lines."""
        if self.theme is None or not lines:
            return
        view, cache, used = self.view, {}, {}
        blocks = {}   # block -> (fills, underlines)
        link_blocks = {}  # block -> link regions
        first_line = FIRST_HISTORY_LINE + (first_abs - screen.history_base)
        for i, (text, runs) in enumerate(lines):
            spans = screen.history_links.get(first_abs + i)
            base = view.text_point(first_line + i, 0)
            block = (first_abs + i) // HISTORY_BLOCK
            if spans:
                link_blocks.setdefault(block, []).extend(_link_regions(base, spans))
            fills, underlines = blocks.setdefault(block, ({}, {}))
            styled = self._styles_for(runs, cache)
            gaps = _gap_regions(base, len(text), styled)
            if gaps:
                fills.setdefault(styles.BACKGROUND_SCOPE, []).extend(gaps)
            for start, length, style in styled:
                scope = style.scope()
                used[scope] = style
                region = sublime.Region(base + start, base + start + length)
                fills.setdefault(scope, []).append(region)
                if style.underline:
                    underlines.setdefault(scope, []).append(region)
        self.theme.ensure(used.values())
        for block, (fills, underlines) in blocks.items():
            keys = self._add_regions("tdh%d" % block, fills, underlines, merge=True)
            self.history_keys.setdefault(block, set()).update(keys)
        for block, regions in link_blocks.items():
            key = "tdh%dl" % block
            view.add_regions(key, view.get_regions(key) + regions, LINK_SCOPE, "", LINK_FLAGS)
            self.history_keys.setdefault(block, set()).add(key)

    def _paint_images(self, screen):
        """Show inline images (OSC 1337, e.g. imgcat) in phantoms below the
        line they were drawn on."""
        if not screen.placements and not self.image_key:
            return
        view, items, key = self.view, [], []
        base, kept = screen.history_base, len(screen.history)
        for iid, absolute in screen.placements:
            picture = screen.pictures.get(iid)
            rel = absolute - base
            if picture is None or rel < 0 or rel >= kept + len(screen.rows):
                continue
            line = FIRST_HISTORY_LINE + rel + (1 if rel >= kept else 0)
            point = view.text_point(line, 0)
            width, height = _picture_size(picture, view)
            key.append((point, iid, width, height))
            html_key = (iid, width, height)
            if html_key not in self.image_html:
                self.image_html[html_key] = _picture_html(picture, width, height)
            items.append(sublime.Phantom(
                sublime.Region(point, point), self.image_html[html_key], sublime.LAYOUT_BELOW))
        # Always reconcile: rewriting a line or a full redraw can erase a
        # phantom, and PhantomSet.update puts back any that went missing.
        self.image_phantoms.update(items)
        key = tuple(key)
        if key != self.image_key:
            self.image_key = key
            live = set((k[1], k[2], k[3]) for k in key)
            for stale in [k for k in self.image_html if k not in live]:
                del self.image_html[stale]

    def _forget_history_before(self, first_abs):
        """Drop the region keys of blocks whose lines have all been trimmed."""
        for block in [b for b in self.history_keys if (b + 1) * HISTORY_BLOCK <= first_abs]:
            for key in self.history_keys.pop(block):
                self.view.erase_regions(key)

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
        """Colour the live screen rows (redone every frame)."""
        view, theme = self.view, self.theme
        if theme is None:
            return
        cache, used = {}, {}
        fills, underlines, link_regions = {}, {}, []
        first = self.strip_line + 1
        strip = view.text_point(self.strip_line, 0)
        if self.active is not None:
            fills[styles.BACKGROUND_SCOPE] = [sublime.Region(strip, strip + 2)]
        for y, (text, runs) in enumerate(screen.rows):
            spans = screen.row_links[y] if y < len(screen.row_links) else None
            base = view.text_point(first + y, 0)
            if spans:
                link_regions.extend(_link_regions(base, spans))
            styled = self._styles_for(runs, cache)
            gaps = _gap_regions(base, len(text), styled)
            if gaps:
                fills.setdefault(styles.BACKGROUND_SCOPE, []).extend(gaps)
            for start, length, style in styled:
                scope = style.scope()
                used[scope] = style
                region = sublime.Region(base + start, base + start + length)
                fills.setdefault(scope, []).append(region)
                if style.underline:
                    underlines.setdefault(scope, []).append(region)
        theme.ensure(used.values())
        keys = self._add_regions("td", fills, underlines)
        if link_regions:
            view.add_regions("tdl", link_regions, LINK_SCOPE, "", LINK_FLAGS)
            keys.add("tdl")
        for stale in self.region_keys - keys:
            view.erase_regions(stale)
        self.region_keys = keys

    def cursor_point(self):
        """Buffer point of the terminal cursor, or None when it is hidden."""
        screen = self.active.screen if self.active else None
        if screen is None:
            return None
        cursor = screen.cursor
        if cursor is None:
            # Programs that draw their own cursor hide the terminal's, and the
            # caret must not wander to some other row. Before any output has
            # arrived, show it at the start of the screen.
            if any(text.strip() for text, _ in screen.rows):
                return None
            cursor = (0, 0)
        line = self.view.line(self.view.text_point(self.strip_line + 1 + cursor[1], 0))
        return min(line.begin() + cursor[0], line.end())

    def place_cursor(self, force=False):
        """Put Sublime's caret on the terminal cursor, unless the user has a
        selection going (so copy still works)."""
        selection = self.view.sel()
        if not force and (self.pointer_busy() or any(not region.empty() for region in selection)):
            return
        point = self.cursor_point()
        if len(selection) == 1 and selection[0] == sublime.Region(point, point):
            return
        selection.clear()
        if point is not None:
            selection.add(sublime.Region(point, point))

    def pointer_busy(self):
        return time.time() < self.pointer_until

    def pointer_down(self):
        """A mouse press in the panel: it may be the start of a drag."""
        self.pointer_until = time.time() + POINTER_HOLD_S

    def restore_caret(self):
        """A click or an edit moved the caret off the terminal cursor: put it
        back, as a terminal never lets the cursor wander. A selection made to
        copy text is left alone."""
        if not self.restoring and self.visible():
            if all(r.empty() for r in self.view.sel()):
                # Wait out a mouse press: snapping back at once would move
                # the anchor of a drag away from where the user clicked.
                self.restore_token += 1
                token = self.restore_token
                sublime.set_timeout(lambda: self._restore_later(token), CARET_RESTORE_DELAY_MS)
            return

    def _restore_later(self, token):
        if token != self.restore_token:
            return
        if self.pointer_busy():
            sublime.set_timeout(lambda: self._restore_later(token), CARET_RESTORE_DELAY_MS)
            return
        if not self.restoring and self.visible():
            self.restoring = True
            try:
                self.place_cursor()
            finally:
                self.restoring = False

    def cell_at(self, event):
        """Screen cell (col, row) under a mouse event, or None when the event
        is outside the live screen (on the tab strip or in the history)."""
        view = self.view
        em, line = view.em_width(), view.line_height()
        if em <= 0 or line <= 0:
            return None
        x, y = view.window_to_layout((event["x"], event["y"]))
        origin = view.text_to_layout(view.text_point(self.strip_line + 1, 0))
        col, row = int((x - origin[0]) // em), int((y - origin[1]) // line)
        if row < 0 or col < 0:
            return None
        return (col, row)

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

def _clamped_point(view, rowcol):
    row, col = rowcol
    line = view.line(view.text_point(row, 0))
    return min(line.begin() + col, line.end())


class TermdockApplyCommand(sublime_plugin.TextCommand):
    """Internal: edit the panel buffer for one frame.

    Buffer lines: the history, the tab strip line (a single space), and
    the n screen rows, and a trailing blank line to fill the last row's background.
    """

    def run(self, edit, reset, history_lines, history, trim, rows, n):
        view = self.view
        view.set_read_only(False)
        try:
            if reset or view.size() == 0:
                view.erase(edit, sublime.Region(0, view.size()))
                view.insert(edit, 0, " ")       # the tab strip line
                history_lines = 0
            if history:
                # Insert at the start of the strip line. Everything on and
                # below it moves down; regions in the history above end
                # before this point and are left alone.
                at = view.text_point(FIRST_HISTORY_LINE + history_lines, 0)
                view.insert(edit, at, "\n".join(history) + "\n")
                history_lines += len(history)
            if trim:
                first = view.text_point(FIRST_HISTORY_LINE, 0)
                view.erase(edit, sublime.Region(first, view.text_point(FIRST_HISTORY_LINE + trim, 0)))
                history_lines -= trim
            first_row = FIRST_HISTORY_LINE + history_lines + 1
            want = first_row + n + 1
            have = view.rowcol(view.size())[0] + 1
            if have < want:
                view.insert(edit, view.size(), "\n" * (want - have))
            elif have > want:
                end = view.text_point(want - 1, 0)
                view.erase(edit, sublime.Region(end, view.size()))
            # Replacing a line collapses a selection that touches it, which
            # would lose text being selected for copy while output streams in.
            selection = view.sel()
            kept = [(view.rowcol(r.a), view.rowcol(r.b)) for r in selection if not r.empty()]
            for y, text in rows:
                line = view.line(view.text_point(first_row + y, 0))
                if view.substr(line) != text:
                    view.replace(edit, line, text)
            if kept:
                selection.clear()
                for start, end in kept:
                    selection.add(sublime.Region(_clamped_point(view, start), _clamped_point(view, end)))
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
    """Close the active terminal, or the one with this tag."""

    def run(self, tag=None, confirm=True):
        dock = dock_for(self.window, create=False)
        session = (dock.find(tag) if tag else dock.active) if dock else None
        if session:
            dock.close(session, confirm=confirm and not tag)


def _shell_argv(command):
    """argv that runs a shell command line, as Sublime's own exec does."""
    if sublime.platform() == "windows":
        return [os.environ.get("COMSPEC") or "cmd.exe", "/d", "/c", command]
    bash = shutil.which("bash")
    if not bash:
        return ["/bin/sh", "-c", command]
    return [bash, "-l", "-c", command] if sublime.platform() == "osx" else [bash, "-c", command]


def _command_argv(cmd=None, shell_cmd=None):
    if shell_cmd:
        return _shell_argv(shell_cmd)
    if isinstance(cmd, str) and cmd.strip():
        return _shell_argv(cmd)
    if isinstance(cmd, (list, tuple)) and cmd:
        return [str(part) for part in cmd]
    return None


class TermdockOpenCommand(sublime_plugin.WindowCommand):
    """Open a terminal tab: a profile's shell, or any command. For other
    plugins and key bindings; see docs/api.md.

    With a tag and reuse (the default), a tab with that tag whose program
    still runs is shown instead of opening another."""

    def run(self, cmd=None, shell_cmd=None, profile=None, cwd=None, env=None,
            title=None, tag=None, reuse=True, focus=True):
        dock = dock_for(self.window)
        existing = dock.find(tag) if tag else None
        if existing is not None and reuse and not existing.exited:
            dock.show(focus=focus)
            dock.activate(existing)
            return
        argv = _command_argv(cmd, shell_cmd)
        if argv:
            chosen = {"name": title or os.path.basename(argv[0]), "cmd": argv}
        else:
            profiles = available_profiles()
            if profile:
                chosen = next((p for p in profiles if p["name"] == profile), None)
                if chosen is None:
                    sublime.error_message("TermDock: no usable profile named %r." % profile)
                    return
            else:
                chosen = default_profile(profiles, self.window)
                if chosen is None:
                    sublime.error_message("TermDock: none of the configured profiles are installed.")
                    return
        dock.open(chosen, cwd=cwd, env=env, name=title if not argv else None, tag=tag,
                  focus=focus, replace=existing if existing is not None and existing.exited else None)


class TermdockSendCommand(sublime_plugin.WindowCommand):
    """Send text to the active terminal, or the one with this tag. paste
    (the default) sends it as a paste, bracketed when the program asks;
    enter presses Enter afterwards."""

    def run(self, text="", tag=None, enter=False, paste=True, show=False):
        dock = dock_for(self.window, create=False)
        session = (dock.find(tag) if tag else dock.active) if dock else None
        if session is None or session.exited:
            sublime.status_message("TermDock: no terminal%s to send to" % (" tagged %r" % tag if tag else ""))
            return
        if text:
            session.send("paste" if paste else "text", text=text)
        if enter:
            session.send("key", key="enter")
        if show:
            dock.show(focus=False)
            dock.activate(session)


class TermdockExecCommand(sublime_plugin.WindowCommand):
    """A build system target: runs the build in a terminal tab.

        "target": "termdock_exec", "cancel": {"kill": true}

    Takes the arguments of Sublime's exec (cmd, shell_cmd, working_dir, env,
    path, file_regex, line_regex) plus tab (the tab's name, default "Build"),
    reuse (run again in the same tab, default true) and focus."""

    def run(self, cmd=None, shell_cmd=None, working_dir="", env=None, path=None,
            file_regex="", line_regex="", kill=False, tab="Build", reuse=True,
            focus=False, update_phantoms_only=False, update_annotations_only=False, **_ignored):
        if update_phantoms_only or update_annotations_only:
            return
        dock = dock_for(self.window)
        tag = "termdock-exec:%s" % tab
        existing = dock.find(tag)
        if kill:
            if existing is not None and not existing.exited:
                existing.send("kill")
                sublime.status_message("TermDock: %s cancelled" % tab)
            return
        argv = _command_argv(cmd, shell_cmd)
        if not argv:
            sublime.error_message("TermDock: the build has no cmd or shell_cmd.")
            return
        extra = {}
        for key, value in (env or {}).items():
            extra[key] = os.path.expandvars(str(value))
        if path:
            extra["PATH"] = os.path.expandvars(path)
        cwd = working_dir or _start_dir(self.window)
        info = {"file_regex": file_regex, "line_regex": line_regex, "base_dir": cwd}
        dock.open({"name": tab, "cmd": argv}, cwd=cwd, env=extra, tag=tag, focus=focus,
                  replace=existing if reuse else None, exec_info=info)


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
            dock.save()
            dock.focus()

        self.window.show_input_panel("Tab name:", session.label(), done, None, None)


class TermdockTextCommand(sublime_plugin.TextCommand):
    """Typed characters (bound to <character>) and literal text."""

    def run(self, edit, character=None, text=None):
        session = _active_session(self.view)
        if session:
            session.send("text", text=character if character is not None else (text or ""))
            session.dock.place_cursor(force=True)
            session.dock.follow()


class TermdockKeyCommand(sublime_plugin.TextCommand):
    def run(self, edit, key, mods=None):
        session = _active_session(self.view)
        if session:
            session.send("key", key=key, mods=mods or [])
            session.dock.place_cursor(force=True)
            session.dock.follow()


class TermdockPasteCommand(sublime_plugin.TextCommand):
    def run(self, edit):
        session = _active_session(self.view)
        if session:
            session.send("paste", text=sublime.get_clipboard())
            session.dock.place_cursor(force=True)
            session.dock.follow()


class TermdockScrollCommand(sublime_plugin.TextCommand):
    """Scroll through the history from the keyboard: pages, lines, or to an end."""

    def run(self, edit, pages=0, lines=0, to=None):
        dock = dock_for(self.view.window(), create=False)
        if not dock or not dock.active or dock.active.screen.alt:
            return
        view = dock.view
        line = view.line_height()
        home = dock.home_y()
        if to == "bottom":
            dock.follow()
            return
        if to == "top":
            target = 0
        else:
            page = max(line, view.viewport_extent()[1] - 2 * line)
            target = view.viewport_position()[1] - (lines * line + pages * page)
        if target >= home - line * 0.5:
            dock.follow()
        else:
            dock.following = False
            view.set_viewport_position((0, max(0, target)), True)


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
    col = point - line.begin()
    url = _hyperlink_at(session, view.rowcol(point)[0], col)
    if url:
        path = links.file_url_path(url)
        if path is None:
            webbrowser.open(url)
        elif os.path.isfile(path):
            session.dock.window.open_file(path)
        else:
            sublime.status_message("TermDock: no file %s" % path)
        return True
    target = links.target_at(view.substr(line), col)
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


def _hyperlink_at(session, line, col):
    """URL of the OSC 8 hyperlink at a buffer line and code point column."""
    dock, screen = session.dock, session.screen
    if line < dock.strip_line:
        return screen.history_link(line - FIRST_HISTORY_LINE, col)
    if line > dock.strip_line:
        return screen.row_link(line - dock.strip_line - 1, col)
    return None


def _gap_regions(base, length, styled):
    """Regions covering the cells of a line that no styled run covers, plus its
    line break (which carries the fill to the panel's edge), so the background
    can be painted without overlapping the coloured runs."""
    out, pos = [], 0
    for start, run_length, _ in sorted(styled, key=lambda item: item[0]):
        if start > pos:
            out.append(sublime.Region(base + pos, base + start))
        pos = max(pos, start + run_length)
    out.append(sublime.Region(base + pos, base + length + 1))
    return out


def _picture_size(picture, view):
    """Display size in pixels of an inline image: what the program asked for
    (cells, Npx or N%), else its own size, never wider than the panel."""
    natural_w, natural_h = float(picture.get("w") or 1), float(picture.get("h") or 1)
    args = picture.get("args") or {}
    extent = view.viewport_extent()
    room_w = max(50.0, extent[0] - 3 * view.em_width())
    room_h = max(50.0, extent[1] * 0.9)

    def dimension(value, cell, total):
        value = (value or "").strip().lower()
        try:
            if value.endswith("px"):
                return float(value[:-2])
            if value.endswith("%"):
                return float(value[:-1]) * total / 100.0
            return float(value) * cell if value and value != "auto" else None
        except ValueError:
            return None

    want_w = dimension(args.get("width"), view.em_width(), room_w)
    want_h = dimension(args.get("height"), view.line_height(), room_h)
    if want_w and want_h and args.get("preserveaspectratio", "1") != "0":
        scale = min(want_w / natural_w, want_h / natural_h)
        want_w, want_h = natural_w * scale, natural_h * scale
    elif want_w:
        want_h = want_h or natural_h * want_w / natural_w
    elif want_h:
        want_w = natural_w * want_h / natural_h
    else:
        want_w, want_h = natural_w, natural_h
    shrink = min(1.0, room_w / want_w, room_h / want_h)
    return max(1, int(want_w * shrink)), max(1, int(want_h * shrink))


def _picture_html(picture, width, height):
    data = picture.get("data", "")
    kind = "jpeg" if data.startswith("/9j/") else "gif" if data.startswith("R0lGOD") else "png"
    return (
        '<body id="termdock-image" style="margin: 0; padding: 4px 0">'
        '<img src="data:image/%s;base64,%s" width="%d" height="%d"></body>'
    ) % (kind, data, width, height)


def _link_regions(base, spans):
    return [sublime.Region(base + start, base + start + length) for start, length, _ in spans]


def _send_click(view, args):
    """Report a click to a program that asked for mouse events. Returns True
    if it was sent."""
    session = _active_session(view)
    event = args.get("event")
    if (session is None or not session.screen.mouse or not event
            or not option("mouse_reporting", True)):
        return False
    cell = session.dock.cell_at(event)
    if cell is None:
        return False
    button = MOUSE_BUTTONS.get(event.get("button", 1), "left")
    mods = [m for m, on in (event.get("modifier_keys") or {}).items()
            if on and m in ("alt", "ctrl")]
    session.send("mouse", x=cell[0], y=cell[1], button=button, mods=mods)
    return True


def _save_option(key, value):
    settings().set(key, value)
    sublime.save_settings(SETTINGS_FILE)


class TermdockSetupAgentsCommand(sublime_plugin.WindowCommand):
    """Turn on the settings Copilot CLI, Claude Code and Codex need to signal
    TermDock when a turn ends or they wait for you."""

    def run(self):
        lines = []
        for name, path, changed, error in agents.setup_all():
            if error:
                lines.append("%s: %s" % (name, error))
            elif changed:
                lines.append("%s: updated %s" % (name, path))
            else:
                lines.append("%s: already set up" % name)
        sublime.message_dialog("TermDock\n\n%s\n\nRestart the agents in your terminal tabs to pick it up."
                               % "\n".join(lines))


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
            ours = bool(view.settings().get("termdock_view"))
            _panel_focus[window.id()] = ours
            dock = _docks.get(window.id())
            if dock is not None and dock.focused != ours:
                dock.set_focused(ours)

    def on_deactivated(self, view):
        # also fires when Sublime itself loses focus
        window = view.window()
        if window is not None and view.settings().get("termdock_view"):
            dock = _docks.get(window.id())
            if dock is not None:
                dock.set_focused(False)

    def on_query_context(self, view, key, operator, operand, match_all):
        # Key bindings that send a key to the terminal carry this context, so
        # "passthrough_keys" can hand individual keys back to Sublime.
        if key == "termdock.sends":
            return operand not in (option("passthrough_keys", []) or [])
        return None

    def on_text_command(self, view, name, args):
        if name != "drag_select" or not args or not view.settings().get("termdock_view"):
            return None
        # cmd+click (ctrl+click on Windows/Linux) arrives as an additive
        # drag_select; in the terminal it opens the link or file under it.
        if args.get("additive"):
            event = args.get("event")
            if event and option("open_links", True) and _open_at(view, event):
                return ("termdock_noop", {})
            return None
        dock = dock_for(view.window(), create=False)
        if dock is not None:
            dock.pointer_down()
            # Only take focus when the terminal does not have it: calling
            # focus_view on every press can disturb the drag that selects text.
            if not dock.focused:
                dock.focus()
        # A plain click is reported to a program that asked for the mouse (vim,
        # htop, tmux) but still reaches Sublime, so dragging selects text to copy.
        if not args.get("extend"):
            _send_click(view, args)
        return None

    def on_selection_modified(self, view):
        if view.settings().get("termdock_view"):
            dock = dock_for(view.window(), create=False)
            if dock is not None:
                dock.restore_caret()

    def on_selection_modified_async(self, view):
        if not view.settings().get("termdock_view") or not option("copy_on_select", False):
            return
        text = "\n".join(view.substr(r) for r in view.sel() if not r.empty())
        if text:
            sublime.set_clipboard(text)

    def on_pre_close_window(self, window):
        dock = _docks.pop(window.id(), None)
        if dock:
            dock.close_all()
        _panel_focus.pop(window.id(), None)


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
    try:
        _restore()
    except Exception as exc:   # never let a failed reattach break loading
        print("TermDock: could not reattach terminals:", exc)


def plugin_unloaded():
    global _sidecar
    settings().clear_on_change("termdock")
    sublime.load_settings(PREFS_FILE).clear_on_change("termdock")
    if isinstance(_sidecar, SocketSidecar) and _survives_reload():
        # A reload (or an upgrade): leave the programs running in the sidecar
        # and remember the tabs, so plugin_loaded can pick them up again.
        for dock in list(_docks.values()):
            dock.save()
        _sidecar.detach()
    else:
        for dock in list(_docks.values()):
            dock.close_all()
        if _sidecar is not None:
            _sidecar.stop()
    _sidecar = None
    _docks.clear()
    _sessions.clear()
    _panel_focus.clear()
