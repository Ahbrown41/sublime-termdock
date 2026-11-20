# TermDock

A tabbed terminal dock for Sublime Text 4.

- **Tabs inside the terminal panel** – a tab strip at the top of the bottom panel, separate from your file tabs. Click to switch, `×` to close, `+` for a new terminal, `▾` to pick a shell.
- **Shell profiles** – bash, zsh, fish, PowerShell, cmd, Git Bash, WSL, or anything else you add (command, args, env, start directory, theme).
- **Follows your Sublime colour scheme** – the default `auto` theme takes background, text, caret, selection and the ANSI palette from the active scheme and updates when you switch. Fixed themes (Dracula, Solarized Dark, One Light, or your own) can be set globally or per profile.
- **Colour** – 16 / 256 / truecolor, reverse, faint, underline.
- **Out-of-process** – a small Go sidecar (`termdockd`) owns the PTYs, the VT emulation and the scrollback, and sends only changed rows. Sublime's plugin host just paints.

> Status: early. The sidecar and the plugin plumbing are covered by automated tests; the plugin has **not yet been run inside Sublime Text** (see [Known gaps](#known-gaps)).

## Install (from source)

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

The plugin looks for `bin/termdockd-<os>-<arch>`, then `bin/termdockd`, then `termdockd` on `PATH`, or set `sidecar_path` in the settings. `make dist` cross-compiles all six OS/arch pairs.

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
| Copy | `ctrl+shift+c` (or `ctrl+c` with a selection) | `cmd+c` |
| Paste | `ctrl+shift+v`, `shift+insert` (`ctrl+v` on Windows) | `cmd+v` |

All shortcuts except the toggle only apply while the dock has focus. Everything is also in the command palette under `TermDock:`, including **Rename Terminal**, **Send Selection to Terminal** and **Open Scrollback in Buffer** (the whole scrollback as a normal, searchable buffer).

## Configure

**Preferences → Package Settings → TermDock** has Settings, Key Bindings, Select Theme… and Select Default Shell…. The same entries are in the command palette, and the terminal commands are under **Tools → TermDock**.

| Area | Options |
|---|---|
| Shells | `profiles`, `default_profile`, `start_directory`, `env` |
| Tabs and lifecycle | `close_on_exit`, `confirm_close`, `hide_on_last_close`, `tab_title`, `tab_max_length`, `tab_close_button` |
| Look | `theme`, `themes`, `theme_overrides`, `font_face`, `font_size`, `line_padding_top` / `_bottom`, `padding`, `block_caret`, `caret_style`, `bold_as_bright` |
| Behaviour | `copy_on_select`, `bell`, `passthrough_keys`, `scrollback_lines` |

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
Sublime plugin (Python)  <-- JSON lines over stdio -->  termdockd (Go)
 paints rows + regions                                   PTY / ConPTY per tab
 tab strip, keys, themes                                 VT emulator + scrollback
                                                         row diffing, ~60 fps cap
```

The panel only ever holds the visible grid (one reserved line for the tab strip, then the rows), so the tab strip stays put and Sublime never has to manage a huge buffer. Scrollback lives in the sidecar. Protocol: [`docs/protocol.md`](docs/protocol.md).

## Known gaps

- **Not yet run in a real Sublime Text.** `tests/test_plugin_smoke.py` drives the plugin against a fake of the Sublime API plus the real sidecar, which checks the plumbing but not how Sublime actually draws. Expect a round of fixes on first run – most likely candidates: tab strip height/position, panel sizing, and key bindings that clash with other packages.
- **Windows is untested.** It cross-compiles (ConPTY via go-pty) but has not been run.
- **Bulk output is slower than it should be** – about 25k lines/s (`seq 1 300000` ≈ 12 s). The cost is in the emulator library's scroll path (`BenchmarkEmulatorLines` in `sidecar/`). The editor stays responsive meanwhile, but this is the top performance item.
- **Mouse wheel does not scroll the scrollback** (use the keys above). Sublime mouse bindings are global, so this needs care.
- **Bold / italic** depend on Sublime honouring `font_style` for region scopes; bold falls back to the bright colour (`bold_as_bright`). Strikethrough and blink are not drawn.
- No mouse reporting to programs, no clickable links or `file:line` yet.
- Terminals do not survive a Sublime restart or plugin reload.

## Development

```bash
make test
```

runs `go vet`, the sidecar tests under the race detector, and the Python tests. `make keymaps` regenerates the keymap files from `tools/gen_keymaps.py`.
