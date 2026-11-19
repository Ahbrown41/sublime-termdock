"""Sidecar process client and the plugin-side screen model.

No Sublime imports here so this module can be unit tested on its own.
"""

import json
import subprocess
import sys
import threading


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
            if self.on_exit:
                self.on_exit()


class Screen(object):
    """The last known contents of one session's grid."""

    def __init__(self):
        self.rows = []          # list of (text, runs); runs are [start, len, fg, bg, attrs]
        self.cursor = None      # (x, y) in code points / rows, or None when hidden
        self.scrollback = 0
        self.offset = 0
        self.alt = False

    def apply(self, frame):
        """Fold a frame event in. Returns the sorted list of rows that changed,
        or None when the grid height changed and everything must be redrawn."""
        n = frame.get("n", len(self.rows))
        resized = n != len(self.rows)
        if n < len(self.rows):
            del self.rows[n:]
        while len(self.rows) < n:
            self.rows.append(("", []))
        changed = []
        for row in frame.get("rows") or []:
            y = row["y"]
            if 0 <= y < n:
                self.rows[y] = (row.get("t", ""), row.get("r") or [])
                changed.append(y)
        cur = frame.get("cur") or {}
        self.cursor = (cur.get("x", 0), cur.get("y", 0)) if cur.get("vis") else None
        self.scrollback = frame.get("sb", 0)
        self.offset = frame.get("off", 0)
        self.alt = bool(frame.get("alt"))
        return None if resized else sorted(changed)
