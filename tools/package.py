"""Build one ready-to-install TermDock package per platform.

    python3 tools/package.py            # after `make dist`

For every sidecar in bin/ (termdockd-<os>-<arch>[.exe]) this writes
dist/TermDock-<platform>.sublime-package, a zip holding the plugin files
(everything git tracks, minus the Go sources, tests and tooling) and that one
binary, marked executable. <platform> uses Package Control's names
(osx-arm64, linux-x64, windows-x64, ...), which the channel entry matches on.

The package carries a `.no-sublime-package` marker, so Package Control
unpacks it into Packages/TermDock, where the sidecar can be run.
"""

import os
import subprocess
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Tracked paths that users do not need.
EXCLUDE_PREFIXES = (".github/", ".claude/", "sidecar/", "tests/", "tools/")
EXCLUDE_FILES = {".gitignore", "Makefile", "repository.json"}  # keep .python-version: picks the 3.8 plugin host

# Go os/arch -> Package Control platform.
PLATFORMS = {
    ("darwin", "amd64"): "osx-x64",
    ("darwin", "arm64"): "osx-arm64",
    ("linux", "amd64"): "linux-x64",
    ("linux", "arm64"): "linux-arm64",
    ("windows", "amd64"): "windows-x64",
    ("windows", "arm64"): "windows-arm64",
}


def plugin_files():
    out = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    for path in out.decode("utf-8").split("\0"):
        if not path or path in EXCLUDE_FILES or path.startswith(EXCLUDE_PREFIXES):
            continue
        yield path


def add(zf, src, arcname, executable=False):
    info = zipfile.ZipInfo.from_file(src, arcname)
    info.compress_type = zipfile.ZIP_DEFLATED
    mode = 0o755 if executable else 0o644
    info.external_attr = (0o100000 | mode) << 16  # regular file + permissions
    info.create_system = 3  # unix, so the permission bits are honoured
    with open(src, "rb") as f:
        zf.writestr(info, f.read())


def main():
    files = list(plugin_files())
    if ".no-sublime-package" not in files:
        sys.exit("package.py: .no-sublime-package is not tracked by git")
    dist = os.path.join(ROOT, "dist")
    os.makedirs(dist, exist_ok=True)
    built = 0
    for (goos, goarch), platform in sorted(PLATFORMS.items()):
        exe = ".exe" if goos == "windows" else ""
        binary = "bin/termdockd-%s-%s%s" % (goos, goarch, exe)
        if not os.path.isfile(os.path.join(ROOT, binary)):
            print("skip %s (no %s; run `make dist`)" % (platform, binary))
            continue
        target = os.path.join(dist, "TermDock-%s.sublime-package" % platform)
        with zipfile.ZipFile(target, "w") as zf:
            for path in files:
                add(zf, os.path.join(ROOT, path), path)
            add(zf, os.path.join(ROOT, binary), binary, executable=True)
        print(os.path.relpath(target, ROOT))
        built += 1
    if not built:
        sys.exit("package.py: no sidecar binaries in bin/")


if __name__ == "__main__":
    main()
