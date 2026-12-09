# Testing TermDock in Sublime Text

`make test` covers the sidecar against real PTYs (and ConPTY on Windows CI) and drives the plugin against a fake Sublime API. It cannot show how Sublime itself draws, scrolls, focuses or handles the mouse. This checklist covers that, by hand, in real Sublime Text 4.

Run it on each platform before a release, and before TermDock goes into Package Control's default channel. Record the results in a [platform report](../.github/ISSUE_TEMPLATE/platform-report.md) issue, one per platform.

| Platform | Shells to try | Notes |
|---|---|---|
| macOS (Apple silicon, Intel) | zsh, bash, fish | Desktop notifications come from Script Editor; allow them in System Settings. |
| Linux (X11 and Wayland, e.g. Ubuntu LTS) | bash, zsh, fish | Notifications need `notify-send` (libnotify). Check both a HiDPI and a normal display. |
| Windows 10 and 11 | PowerShell, pwsh, cmd, Git Bash, WSL | ConPTY needs Windows 10 1809+. Reload survival is not available on Windows (stdio sidecar). |

Install the way users do: the platform's `.sublime-package` from `make package` (or a release) in `Installed Packages`, with no `Packages/TermDock` checkout shadowing it.

## 1. Install and start

- [ ] First toggle (alt+`) opens the dock with the default shell; no error dialogs, nothing in the console (View > Show Console) except TermDock lines you expect.
- [ ] **Select Default Shell** lists only the shells installed here; each one starts.
- [ ] The tab strip shows; `+` opens a tab, `▾` opens the shell picker, `×` closes.

## 2. Typing and keys

- [ ] Letters, digits, punctuation, non-ASCII (é, ü, 日本), and emoji reach the shell.
- [ ] enter, tab completion, backspace, arrows, home/end, ctrl+a/e/u/w/r/c/d/z, alt+b/f.
- [ ] Copy (cmd+c / ctrl+shift+c) and paste (cmd+v / ctrl+shift+v); a multi-line paste into the shell is not run line by line (bracketed paste).
- [ ] `passthrough_keys` hands a key back to Sublime.

## 3. Output and colour

- [ ] `ls --color`, 256 colours and truecolor (`printf '\e[38;2;255;100;0mTC\e[0m\n'`), bold, faint, italic, underline, reverse.
- [ ] Colours follow the Sublime colour scheme (`theme: auto`) and change when you switch schemes; fixed themes work.
- [ ] The panel background matches around and below the text (try a theme that tints panels).
- [ ] `seq 1 100000` stays responsive; Sublime does not freeze.

## 4. Scrollback, selection and the caret

- [ ] Wheel/trackpad scrolls history smoothly; the "back to live" hint appears and works; typing returns to the live screen.
- [ ] shift+pageup/pagedown, shift+home/end.
- [ ] Drag to select text, including while output is streaming; copy it.
- [ ] The caret sits on the shell's cursor and returns there after a click.
- [ ] **Open Scrollback in Buffer** shows everything.

## 5. Full-screen programs and the mouse

- [ ] vim / nano / less / htop draw correctly and resize with the panel.
- [ ] The wheel scrolls in less and vim; clicks reach vim (`set mouse=a`) and htop.
- [ ] Resizing the panel resizes the shell (`stty size` changes).

## 6. Links and images

- [ ] cmd+click / ctrl+click opens a URL, an OSC 8 link (`ls --hyperlink`), and `path/to/file.py:12:3` at that line (try after `cd` into another folder).
- [ ] `scripts/imgcat.sh some.png` (and iTerm2's `imgcat`, if installed) shows the image; it survives showing/hiding the panel.

## 7. Agent CLIs and notifications

- [ ] **Set Up Agent CLI Notifications** reports what it changed.
- [ ] An agent (Claude Code, Copilot CLI or Codex) finishing a turn while you are in the editor: orange dot on the tab, status message, desktop notification.
- [ ] `printf '\a'` in a background tab marks it.

## 8. Builds and the API

With a build system using `"target": "termdock_exec"` (see [api.md](api.md)):

- [ ] Build (cmd+b / ctrl+b) runs in a **Build** tab without taking keyboard focus; colours show.
- [ ] A failing build shows `✗ <code>` on the tab and in the status bar; a passing one `✓`.
- [ ] With a `file_regex`, F4 / shift+F4 jump to the errors (relative paths resolve against `working_dir`).
- [ ] Building again reuses the tab; **Build: Cancel** stops a long build.
- [ ] From the console: `window.run_command("termdock_open", {"cmd": ["python3"], "tag": "py"})`, then `window.run_command("termdock_send", {"tag": "py", "text": "print(42)", "enter": True})`.

## 9. Reload survival (macOS, Linux)

- [ ] Start `top` (or a long `sleep`) in one tab and type some output in another. Save any file in the TermDock package (or run `sublime_plugin.reload_plugin("TermDock.termdock")` from the console). The tabs come back with their names and output, `top` still runs, and typing works.
- [ ] Start a build that ends during the reload (`sleep 2; exit 3`): it comes back as `✗ 3` with its output.
- [ ] Quit Sublime with terminals open: their programs end within `reattach_seconds` (60 s by default); on the next start no old tabs come back and no `termdockd` is left running.
- [ ] With `"reattach_seconds": 0`, a reload closes the terminals (old behaviour).

## 10. Windows specifics

- [ ] PowerShell, cmd, Git Bash and WSL profiles start, show colour, and exit cleanly (`exit`).
- [ ] Desktop notifications appear as toasts.
- [ ] Paths like `C:\src\app.py:10` open from a click.
- [ ] Builds with `shell_cmd` (run through `cmd.exe /d /c`) handle quoted arguments.
