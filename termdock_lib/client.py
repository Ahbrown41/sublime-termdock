"""Sidecar process client and the plugin-side screen model.

No Sublime imports here so this module can be unit tested on its own.
"""

import collections
import json
import os
import socket
import subprocess
import sys
import threading
import time

# Must match the sidecar's protocol constant (sidecar/main.go).
PROTOCOL = 2


class Sidecar(object):
    """Runs termdockd and exchanges newline-delimited JSON with it.

    on_event(dict) is called on the reader thread for every event; on_exit()
    is called once when the process goes away.
    """

    def __init__(self, path, on_event, on_exit=None):
        self.path = path
        self.on_event = on_event
        self.on_exit = on_exit
        self.proc = None
        self._lock = threading.Lock()

    def start(self):
        kwargs = {}
        if sys.platform == "win32":
            info = subprocess.STARTUPINFO()
            info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            kwargs["startupinfo"] = info
            kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        self.proc = subprocess.Popen(
            [self.path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            **kwargs
        )
        thread = threading.Thread(target=self._read, name="termdock-reader")
        thread.daemon = True
        thread.start()

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def send(self, **msg):
        """Send one request. Returns False if the sidecar is gone."""
        if not self.alive():
            return False
        data = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
        with self._lock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (OSError, ValueError):
                return False
        return True

    def stop(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()  # the sidecar kills its sessions and exits on EOF
        except OSError:
            pass
        try:
            proc.wait(timeout=1)
        except Exception:
            proc.kill()

    def detach(self):
        """A stdio sidecar cannot outlive its pipes: same as stop()."""
        self.stop()

    def _read(self):
        proc = self.proc
        try:
            for line in proc.stdout:
                try:
                    event = json.loads(line.decode("utf-8"))
                except ValueError:
                    continue
                self.on_event(event)
        finally:
            proc.stdout.close()
            with self._lock:   # the process is gone: release its stdin pipe too
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
            if self.on_exit:
                self.on_exit()


class SocketSidecar(object):
    """Talks to a termdockd that serves a Unix socket (termdockd --listen).

    Unlike the stdio Sidecar, the process is not tied to this object: it keeps
    its programs running for a grace period after detach(), so the plugin can
    reconnect after a reload and find its terminals still there.
    """

    def __init__(self, path, socket_path, on_event, on_exit=None, grace=60):
        self.path = path
        self.socket_path = socket_path
        self.on_event = on_event
        self.on_exit = on_exit
        self.grace = grace
        self.sock = None
        self.pid = None        # the sidecar's, from its hello
        self.spawned = False   # this object started the process
        self._lock = threading.Lock()

    def connect(self):
        """Connect to a sidecar already listening. Returns False if none is."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(self.socket_path)
        except OSError:
            sock.close()
            return False
        self.sock = sock
        thread = threading.Thread(target=self._read, args=(sock,), name="termdock-reader")
        thread.daemon = True
        thread.start()
        return True

    def start(self, timeout=3.0):
        """Connect, starting the sidecar first if none is listening."""
        if self.connect():
            return
        directory = os.path.dirname(self.socket_path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        proc = subprocess.Popen(
            [self.path, "--listen", self.socket_path, "--grace", "%ds" % max(1, int(self.grace))],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            # its own session: it must outlive this plugin host's children
            start_new_session=True, close_fds=True,
        )
        # Reap it whenever it exits, even long after this object is gone (the
        # thread outlives a plugin reload), so no zombie is left behind.
        reaper = threading.Thread(target=proc.wait, name="termdock-reaper")
        reaper.daemon = True
        reaper.start()
        self.spawned = True
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.connect():
                return
            time.sleep(0.01)
        raise OSError("termdockd did not start listening on %s" % self.socket_path)

    def alive(self):
        return self.sock is not None

    def send(self, **msg):
        """Send one request. Returns False if the connection is gone."""
        sock = self.sock
        if sock is None:
            return False
        data = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
        with self._lock:
            try:
                sock.sendall(data)
            except OSError:
                return False
        return True

    def detach(self):
        """Disconnect, leaving the programs running for the grace period."""
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def stop(self):
        """Kill every program and stop the sidecar."""
        self.send(op="shutdown")
        self.detach()

    def _read(self, sock):
        try:
            with sock.makefile("rb") as stream:
                for line in stream:
                    try:
                        event = json.loads(line.decode("utf-8"))
                    except ValueError:
                        continue
                    if event.get("ev") == "hello":
                        self.pid = event.get("pid")
                    self.on_event(event)
        except (OSError, ValueError):
            pass
        finally:
            ours = self.sock is sock
            if ours:
                self.sock = None
            if ours and self.on_exit:
                self.on_exit()


class Delta(object):
    """What one frame changed, for the painter."""

    __slots__ = ("rows", "history", "trimmed", "reset")

    def __init__(self):
        self.rows = []        # indexes of changed screen rows; None = all of them
        self.history = []     # (text, runs) lines that scrolled off the screen
        self.trimmed = 0      # oldest history lines dropped to stay in budget
        self.reset = False    # history was replaced: redraw everything


class Screen(object):
    """The last known contents of one session: the live grid plus the lines
    that have scrolled off it (the history Sublime scrolls through)."""

    def __init__(self, max_history=10000):
        self.rows = []          # list of (text, runs); runs are [start, len, fg, bg, attrs]
        self.row_links = []     # per row: [start, len, url] hyperlink (OSC 8) spans
        self.cursor = None      # (x, y) in code points / rows, or None when hidden
        self.alt = False
        self.mouse = False      # the program asked for mouse events
        self.history = collections.deque()   # (text, runs), oldest first
        self.history_base = 0   # absolute index of history[0]; only ever grows
        self.history_links = {}  # absolute history index -> link spans (lines that have any)
        self.pictures = {}      # id -> inline image event (data, w, h, args)
        self.placements = []    # (picture id, absolute line) of images in the output
        self._placed_up_to = 0  # highest picture id a frame has placed
        self.max_history = max_history

    def row_link(self, y, col):
        """URL of the hyperlink at code point col of screen row y, or None."""
        if 0 <= y < len(self.row_links):
            return _link_at(self.row_links[y], col)
        return None

    def history_link(self, index, col):
        """URL of the hyperlink at code point col of history[index], or None."""
        return _link_at(self.history_links.get(self.history_base + index), col)

    def add_picture(self, event):
        self.pictures[event.get("iid")] = event

    def _forget_pictures(self):
        """Drop placements that left the history, and pictures nothing shows."""
        self.placements = [p for p in self.placements if p[1] >= self.history_base]
        shown = set(p[0] for p in self.placements)
        for iid in [i for i in self.pictures if i not in shown and i <= self._placed_up_to]:
            del self.pictures[iid]

    def apply(self, frame):
        """Fold a frame event in and report what changed as a Delta."""
        delta = Delta()
        if frame.get("reset"):
            self.history_base += len(self.history)
            self.history.clear()
            self.history_links.clear()
            self.placements = []
            delta.reset = True
        start = self.history_base + len(self.history)
        for line in frame.get("hist") or []:
            item = (line.get("t", ""), line.get("r") or [])
            if line.get("l"):
                self.history_links[self.history_base + len(self.history)] = line["l"]
            self.history.append(item)
            delta.history.append(item)
        # Trim in chunks, not line by line, so the view is not edited at both
        # ends on every frame.
        slack = max(64, self.max_history // 8)
        if len(self.history) > self.max_history + slack:
            drop = len(self.history) - self.max_history
            for _ in range(drop):
                self.history.popleft()
            self.history_base += drop
            for key in [k for k in self.history_links if k < self.history_base]:
                del self.history_links[key]
            delta.trimmed = drop
            if drop >= len(self.history) + drop - len(delta.history):
                # more was dropped than existed before this frame: simpler to
                # redraw than to patch
                delta.reset = True

        for img in frame.get("img") or []:
            self.placements.append((img["i"], start + img["line"]))
            self._placed_up_to = max(self._placed_up_to, img["i"])
        if self.pictures:
            self._forget_pictures()

        n = frame.get("n", len(self.rows))
        resized = n != len(self.rows)
        if n < len(self.rows):
            del self.rows[n:]
            del self.row_links[n:]
        while len(self.rows) < n:
            self.rows.append(("", []))
            self.row_links.append([])
        for row in frame.get("rows") or []:
            y = row["y"]
            if 0 <= y < n:
                self.rows[y] = (row.get("t", ""), row.get("r") or [])
                self.row_links[y] = row.get("l") or []
                delta.rows.append(y)
        delta.rows = None if resized else sorted(delta.rows)
        cur = frame.get("cur") or {}
        self.cursor = (cur.get("x", 0), cur.get("y", 0)) if cur.get("vis") else None
        self.alt = bool(frame.get("alt"))
        self.mouse = bool(frame.get("mouse"))
        return delta


def _link_at(links, col):
    for start, length, url in links or ():
        if start <= col < start + length:
            return url
    return None
