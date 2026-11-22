"""Finding the URL or file reference under a click in terminal output.

No Sublime imports here so this module can be unit tested on its own.
"""

import os
import re

try:
    from urllib.parse import unquote, urlparse
except ImportError:  # pragma: no cover
    from urlparse import unquote, urlparse  # type: ignore

# Python tracebacks: File "app/main.py", line 12
_PY_FRAME = re.compile(r'File "([^"]+)", line (\d+)')
# A quoted path, which may contain spaces: "my dir/a.py":12 or 'b c.txt'
_QUOTED = re.compile(r"""(["'])([^"'\n]+?)\1(?::(\d+)(?::(\d+))?)?""")
_URL = re.compile(r"\bhttps?://[^\s<>\"'`]+")
# A run of path characters, optionally followed by :line or :line:col.
_PATH = re.compile(r"([\w.@%+=~/\\-]+?)(?::(\d+)(?::(\d+))?)?(?=[^\w.@%+=~/\\-]|$)")
_TRAILING = ".,;:!?)]}>'\""


def target_at(text, col):
    """What is at column col of a line of terminal text?

    Returns ("url", url), ("file", path, line, col) with line/col 0 when
    absent, or None. Whether a file actually exists is up to the caller.
    """
    for match in _PY_FRAME.finditer(text):
        if match.start() <= col < match.end():
            return ("file", match.group(1), int(match.group(2)), 0)

    for match in _URL.finditer(text):
        url = match.group(0).rstrip(_TRAILING)
        if match.start() <= col < match.start() + len(url):
            return ("url", url)

    for match in _QUOTED.finditer(text):
        path = match.group(2).strip()
        if match.start() <= col < match.end() and _looks_like_path(path):
            return ("file", path, int(match.group(3) or 0), int(match.group(4) or 0))

    for match in _PATH.finditer(text):
        if not match.group(0) or not (match.start() <= col < match.end()):
            continue
        path = match.group(1).rstrip(".")
        if not path or path.strip("./\\~-") == "":
            return None
        return ("file", path, int(match.group(2) or 0), int(match.group(3) or 0))
    return None


def _looks_like_path(text):
    """Quoted text worth trying as a file: has a directory part or an
    extension (so quoted prose is left alone)."""
    if "/" in text or "\\" in text:
        return True
    return re.search(r"\.\w{1,10}$", text) is not None and " " not in text.split(".")[-1]


def file_url_path(url):
    """The local path of a file:// URL (as sent in OSC 8 links), or None."""
    if not url.startswith("file://"):
        return None
    parsed = urlparse(url)
    path = unquote(parsed.path)
    if os.name == "nt" and re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return path or None


def cwd_path(value):
    """Normalise a working directory report: a plain path, or the file://
    URL that shells send with OSC 7."""
    if not value:
        return ""
    if value.startswith("file://"):
        return unquote(urlparse(value).path)
    return value


def resolve(path, bases):
    """Find path as an existing file, trying each base directory for a
    relative path. Returns the absolute path or None."""
    path = os.path.expanduser(path)
    if os.path.isabs(path):
        return path if os.path.isfile(path) else None
    for base in bases:
        if not base:
            continue
        candidate = os.path.normpath(os.path.join(base, path))
        if os.path.isfile(candidate):
            return candidate
    return None
