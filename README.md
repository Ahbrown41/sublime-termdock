# TermDock

A tabbed terminal dock for Sublime Text 4.

- **Tabs inside the terminal panel** – a tab strip at the top of the bottom panel, separate from your file tabs. Click to switch, `×` to close, `+` for a new terminal, `▾` to pick a shell.
- **Shell profiles** – bash, zsh, fish, PowerShell, cmd, Git Bash, WSL, or anything else you add (command, args, env, start directory, theme).
- **Follows your Sublime colour scheme** – the default `auto` theme takes background, text, caret, selection and the ANSI palette from the active scheme and updates when you switch. Fixed themes (Dracula, Solarized Dark, One Light, or your own) can be set globally or per profile.
- **Colour** – 16 / 256 / truecolor, reverse, faint, underline. The background matches the panel even when your UI theme tints output panels (TermDock reads the theme's `color_scheme_tint`).
- **Terminal-style caret** – the block caret always sits on the terminal's cursor, including after a click, and selecting text to copy still works. Clicking the terminal gives it keyboard focus.
- **Smooth scrollback** – the history lives in the panel itself, so the wheel / trackpad scrolls it with Sublime's own scrolling. While you are scrolled back, a small annotation at the top of the panel shows the tab and a link back to the live screen. In full-screen programs (less, vim) the wheel sends arrow keys.
- **Mouse in terminal programs** – clicks and the wheel go to programs that ask for the mouse (vim with `set mouse=a`, htop, tmux). Dragging still selects text to copy.
- **Clickable output** – cmd+click (ctrl+click on Windows / Linux) opens URLs, OSC 8 hyperlinks (`ls --hyperlink`, gcc, ripgrep; underlined with dots), and paths like `src/main.go:42:7` at that line, resolved against the shell's current directory. Quote paths that contain spaces.
- **Inline images** – programs that use iTerm2's image protocol (`OSC 1337`) show real, full-resolution images below their line, scaled to the panel. Use `scripts/imgcat.sh photo.png` (works over ssh too) or iTerm2's own `imgcat`. Tools that draw with half-block characters instead (such as the Go `imgcat`) are limited to that coarse resolution by design.
- **Knows when a program needs you** – when an agent CLI (Copilot CLI, Claude Code, Codex, …) finishes its turn or waits for approval, its tab gets an orange dot, the status bar says so, and a desktop notification appears if you are not looking at that terminal. Programs that ask are told when the terminal gains or loses focus. See [Agent CLIs](#agent-clis), which also has a one-step setup.
- **Builds in a terminal** – use `"target": "termdock_exec"` in a build system to run builds in a terminal tab: real colours and prompts, `✓` / `✗ code` on the tab, F4 to jump to errors, **Build: Cancel** to stop. Other plugins can open, drive and close terminals with `termdock_open`, `termdock_send` and `termdock_close`. See [Builds and the plugin API](docs/api.md).
- **Survives a plugin reload** – saving a plugin file or upgrading the package no longer kills your terminals: running programs carry on and the tabs come back with their output (macOS and Linux).
- **Out-of-process** – a small Go sidecar (`termdockd`) owns the PTYs, the VT emulation and the scrollback, and sends only changed rows. Sublime's plugin host just paints.

> Status: early. The sidecar and the plugin plumbing are covered by automated tests, and the plugin has been used in Sublime Text on macOS (see [Known gaps](#known-gaps)).

## Install

### Package Control

Command palette → **Package Control: Install Package** → **TermDock**. The package for your OS and CPU (macOS, Linux and Windows, Intel/AMD and ARM) already includes the sidecar, so there is nothing to build.

Until TermDock is in the default channel, add this repository first (**Package Control: Add Repository**), then install as above:

```
https://raw.githubusercontent.com/Ahbrown41/sublime-termdock/main/repository.json
```

Don't add the plain `https://github.com/Ahbrown41/sublime-termdock` URL: Package Control then installs the source tree without the sidecar, and TermDock reports that `termdockd` was not found.

### From source

Needs Sublime Text 4 and Go 1.25+ to build the sidecar.

Clone into your Sublime `Packages` folder as `TermDock` (Preferences → Browse Packages…), then build:

```bash
git clone https://github.com/Ahbrown41/sublime-termdock.git TermDock
```

```bash
cd TermDock && make build
```

On Windows without `make`:

```bash
cd TermDock\sidecar && go build -o ..\bin\termdockd.exe .
```

The plugin looks for `bin/termdockd-<os>-<arch>`, then `bin/termdockd`, then `termdockd` on `PATH`, or set `sidecar_path` in the settings. `make dist` cross-compiles all six OS/arch pairs, and `make package` turns them into the per-platform release packages (see [`docs/releasing.md`](docs/releasing.md)).

## Use

| Action | Linux / Windows | macOS |
|---|---|---|
| Toggle the dock | <kbd>alt</kbd>+<kbd>`</kbd> | <kbd>alt</kbd>+<kbd>`</kbd> |
| New terminal (default shell) | `ctrl+shift+t` | `cmd+t` |
| New terminal (choose shell) | `ctrl+shift+n` | `cmd+shift+t` |
| Close terminal | `ctrl+shift+w` | `cmd+w` |
| Next / previous tab | `ctrl+pagedown` / `ctrl+pageup` | `cmd+shift+]` / `cmd+shift+[` |
| Scroll back a page | `shift+pageup` / `shift+pagedown` | same |
| Scroll back a few lines | `ctrl+shift+up` / `ctrl+shift+down` | `cmd+up` / `cmd+down` |
| Top / bottom of scrollback | `shift+home` / `shift+end` | same |
| Open URL / file under pointer | `ctrl+click` | `cmd+click` |
| Copy | `ctrl+shift+c` (or `ctrl+c` with a selection) | `cmd+c` |
| Paste | `ctrl+shift+v`, `shift+insert` (`ctrl+v` on Windows) | `cmd+v` |

All shortcuts except the toggle only apply while the dock has focus. Everything is also in the command palette under `TermDock:`, including **Rename Terminal**, **Send Selection to Terminal** and **Open Scrollback in Buffer** (the whole scrollback as a normal, searchable buffer).

## Agent CLIs

TermDock reacts to the signals agent CLIs send when they finish a turn or need input: desktop notifications (OSC 9 and OSC 777, which carry a message) and the terminal bell. A tab you are not looking at gets an orange `●` until you switch to it, the status bar shows the message, and notifications also pop up on the desktop. `notifications` and `bell` in the settings choose `"desktop"`, `"status"` or `"none"` for each. Terminals also report focus in/out to programs that ask, so an agent can tell whether you are watching.

To set up Copilot CLI, Claude Code and Codex in one go, run **TermDock: Set Up Agent CLI Notifications** from the command palette, or `make agents` in the package folder. It adds only the keys below to each tool's config (a `.termdock-backup` copy is kept), leaves everything else alone, and skips a JSON file that has comments. Restart the agents afterwards.

Most agents only send these to terminals they recognise, so they need turning on once. By hand:

- **GitHub Copilot CLI**: set `"notifications": true`, `"terminalNotifications": true` and `"beep": true` in `~/.copilot/settings.json` (or `/settings notifications on`, etc. inside Copilot).
- **Claude Code**: in `~/.claude/settings.json` set `"preferredNotifChannel": "iterm2"` (a notification with a message) or `"terminal_bell"` (just the bell).
- **Codex**: in `~/.codex/config.toml`, under `[tui]`, set `notifications = true` and `notification_method = "osc9"`.
- **Anything else** that rings the bell when it is done is picked up the same way.

Desktop notifications use `osascript` on macOS, `notify-send` on Linux (if installed) and a PowerShell toast on Windows. On macOS they appear under Script Editor in System Settings → Notifications, so allow notifications for it there if none show up.

## Configure

**Preferences → Package Settings → TermDock** has Settings, Key Bindings, Select Theme… and Select Default Shell…. The same entries are in the command palette, and the terminal commands are under **Tools → TermDock**.

| Area | Options |
|---|---|
| Shells | `profiles`, `default_profile`, `start_directory`, `env` |
| Tabs and lifecycle | `close_on_exit`, `confirm_close`, `hide_on_last_close`, `tab_title`, `tab_max_length`, `tab_close_button` |
| Look | `theme`, `themes`, `theme_overrides`, `font_face`, `font_size`, `line_padding_top` / `_bottom`, `padding`, `block_caret`, `caret_style`, `bold_as_bright` |
| Behaviour | `wheel_speed`, `mouse_reporting`, `open_links`, `copy_on_select`, `notifications`, `bell`, `passthrough_keys`, `scrollback_lines` |
| Advanced | `reattach_seconds`, `sidecar_path` |

[`TermDock.sublime-settings`](TermDock.sublime-settings) documents each one. Changes apply as soon as you save. `passthrough_keys` hands keys back to Sublime (for example `["ctrl+p", "ctrl+b"]`) instead of sending them to the shell.

A project can override any option in its `.sublime-project`:

```json
{ "settings": { "termdock": { "default_profile": "zsh", "env": { "APP_ENV": "dev" } } } }
```

### Adding a shell

```json
{
	"profiles": [
		{ "name": "bash", "cmd": ["bash", "-l"] },
		{ "name": "prod box", "cmd": ["ssh", "me@prod"], "theme": "Dracula" },
		{ "name": "api", "cmd": ["zsh", "-l"], "cwd": "${folder}/api", "env": { "APP_ENV": "dev" } }
	]
}
```

## How it works

```
Sublime plugin (Python)  <-- JSON lines, Unix socket -->  termdockd (Go)
 paints rows + regions                                   PTY / ConPTY per tab
 tab strip, keys, themes                                 VT emulator + scrollback
                                                         row diffing, ~60 fps cap
```

On macOS and Linux the sidecar runs on its own and serves a Unix socket. When the plugin reloads, it disconnects, the sidecar keeps the programs running for `reattach_seconds`, and the reloaded plugin reconnects, rebuilds the tabs from what it saved in the window's settings, and asks for each screen again. A Sublime restart starts a new plugin host, which shuts the old sidecar down instead. On Windows (Sublime's Python has no Unix sockets) the sidecar talks over stdin/stdout and ends with the plugin.

The panel buffer is the history, then the tab strip line, then the live screen rows. The sidecar streams lines to the plugin as they scroll off the screen, so scrolling back is ordinary Sublime scrolling over real text (selectable and searchable). The view follows the live screen until you scroll up, and re-attaches when you scroll back to the bottom or type. Protocol: [`docs/protocol.md`](docs/protocol.md).

## Known gaps

- **Windows and Linux are untested in Sublime.** CI runs the sidecar against a real ConPTY on Windows and real PTYs on Linux, but the plugin has only been used in Sublime on macOS. Reports from the [testing checklist](docs/testing.md) on other platforms are welcome.
- **The tab strip sits at the top of the live screen**, so it scrolls out of view when you scroll back through history. An annotation on the top line stands in for it (tab name, ‹ › to switch, ↓ live), and typing or `shift+end` also brings you back.
- **Tinted panels are matched by calculation.** Sublime gives plugins no way to read the colour a UI theme tints the panel with, so TermDock reads `color_scheme_tint` from the active `.sublime-theme` file and mixes it into the background. If the text background still differs from the panel (a theme that tints conditionally, or "auto" themes), set `theme_overrides.background` to the panel's colour. The blank line below the live screen is not filled.
- **No caret while a program hides the cursor.** Full-screen programs that draw their own cursor (Copilot CLI) hide the terminal's, so no caret is shown rather than a misplaced one.
- **Inline images** are PNG, JPEG and GIF, drawn as phantoms: rows below an image shift down while it is on screen, so clicks reported to a mouse-aware program can land a few rows off. The Kitty and Sixel protocols are not supported.
- **History is not re-wrapped** when the panel is resized.
- **Bold / italic** depend on Sublime honouring `font_style` for region scopes; bold falls back to the bright colour (`bold_as_bright`). Strikethrough and blink are not drawn.
- **Mouse reporting is clicks and wheel only.** Sublime tells plugins about the press of a click but not the release or drags, so a click is sent as press + release and dragging (selecting in vim, resizing tmux panes) does not reach the program.
- **Unquoted paths with spaces** are not recognised; quote them, or use a program that prints OSC 8 links.
- **Terminals survive a plugin reload, not a Sublime restart**, and only on macOS and Linux. Inline images are not restored after a reload.
- **Builds run in a terminal**, so a build that waits for input waits for you; Sublime's inline error phantoms (`show_errors_inline`) are not shown for TermDock builds.

## Development

```bash
make test
```

runs `go vet`, the sidecar tests under the race detector (including socket mode and reconnecting), and the Python tests: unit tests for the screen model, links and styles, and a smoke test that drives the plugin against a fake Sublime API and the real sidecar. CI runs them on Linux and macOS, and runs the sidecar against a real ConPTY on Windows. Before a release, run the manual checklist in [`docs/testing.md`](docs/testing.md) on each platform; it covers what the fake cannot (drawing, focus, the mouse, builds, reloads). `make keymaps` regenerates the keymap files from `tools/gen_keymaps.py`, and `make agents` sets up agent CLI notifications (see [Agent CLIs](#agent-clis)). `make release VERSION=x.y.z` publishes a release from this machine (needs `gh` logged in or `GITHUB_TOKEN`).

Bulk output throughput is tracked by `BenchmarkEmulatorLines` in `sidecar/`. Two upstream modules are carried with small performance patches under [`sidecar/third_party`](sidecar/third_party/README.md).
