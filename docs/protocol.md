# Sidecar protocol

`termdockd` exchanges one JSON object per line (UTF-8) with the plugin, in one of two modes:

- **stdio** (no arguments): requests on stdin, events on stdout. It exits, killing all sessions, when stdin closes. Used on Windows and when `reattach_seconds` is 0.
- **socket** (`termdockd --listen PATH --grace 60s`): serves a Unix socket (mode 0600). One plugin is connected at a time; a new connection replaces the old one. Sessions keep running while no plugin is connected; after `--grace` without one, or on a `shutdown` request, every program is killed and the sidecar exits (removing the socket). This is what lets terminals survive a plugin reload.

Each connection starts with a `hello` event. The plugin checks its `protocol` and refuses a sidecar that speaks another version.

## Requests

Every request has `op` and a session `id` chosen by the plugin.

| op | fields | effect |
|---|---|---|
| `spawn` | `cmd` (argv), `env` (map), `cwd`, `cols`, `rows`, `scrollback` | start a program on a new PTY |
| `text` | `text` | send literal text (typed characters) |
| `key` | `key`, `mods` (`ctrl`/`alt`/`shift`) | send a named key (`enter`, `up`, `f5`, …) or a single character with modifiers; encoded for the terminal's current modes |
| `paste` | `text` | paste, bracketed when the program asked for it |
| `resize` | `cols`, `rows` | resize the PTY and grid; the next frame carries every row |
| `wheel` | `delta` (lines, + is up) | on the alternate screen, send that many wheel events (when the program asked for the mouse, at the last clicked cell, else the middle of the screen) or up/down arrow keys; ignored on the main screen, where the plugin scrolls its own copy of the history |
| `mouse` | `x`, `y` (screen cell, 0-based), `button` (`left`/`middle`/`right`), `mods` | send a click (press, then release) when the program asked for mouse events; ignored otherwise. Positions are clamped onto the screen |
| `focus` | `focused` (bool) | tell the program the terminal gained or lost focus; sent as `CSI I` / `CSI O` only when the program enabled focus events (mode 1004) |
| `cwd` | | reply with a `cwd` event (`asked: true`) giving the program's working directory (Linux, macOS; empty elsewhere) |
| `refresh` | | make the next frame carry every row and the whole history (as a `reset`) |
| `dump` | | reply with a `dump` event holding scrollback + screen as plain text |
| `kill` | | kill the program; for a session that already ended (see `sessions`), forget it |
| `list` | (no `id`) | reply with a `sessions` event |
| `shutdown` | (no `id`) | socket mode: kill every program and exit |

## Events

| ev | fields | meaning |
|---|---|---|
| `hello` | `version`, `protocol`, `pid` | first event on every connection. `protocol` is 2 (a sidecar without it is protocol 1) |
| `sessions` | `sessions`: `[{"id", "exited", "code"}]` | reply to `list`. A session whose program ended while no plugin was connected is kept, with `exited: true` and its exit `code`, so a reconnecting plugin can `refresh` its final screen; `kill` then forgets it |
| `image` | `iid`, `data` (base64), `w`, `h` (pixels), `args` | an inline image (OSC 1337 `File=`, or `MultipartFile`/`FilePart`/`FileEnd`); the next frame's `img` places it |
| `frame` | see below | history lines and screen rows that changed since the last frame |
| `title` | `title` | the program set the window title |
| `cwd` | `cwd`, `asked` | the shell reported its directory (OSC 7, a `file://` URL), or the reply to a `cwd` request (a path, `asked: true`) |
| `bell` | | BEL |
| `notify` | `title`, `body` | the program sent a desktop notification: OSC 9 (`body` only; ConEmu's numeric OSC 9 subcommands such as `9;4` progress are ignored) or OSC 777 `notify` (`title` and `body`). Each is trimmed and clipped to 500 characters |
| `dump` | `text` | reply to `dump` |
| `exit` | `code` | the program ended; the session is gone |
| `error` | `msg` | a request failed |

### frame

```json
{"ev":"frame","id":"s1","n":24,
 "hist":[{"y":0,"t":"make: done","r":[[0,4,"2","",0]]}],
 "rows":[{"y":3,"t":"$ ls --color","r":[[2,2,"2","",1]]}],
 "cur":{"x":12,"y":3,"vis":true},
 "alt":false}
```

- `n` – grid height. A change means the grid was resized.
- `hist` – lines that scrolled off the top of the screen since the last frame, oldest first (same shape as `rows`; `y` is unused). The plugin appends them to its copy of the history. Each line is sent once.
- `reset` – true when the plugin must drop its history first: the program cleared the scrollback, or a `refresh` was asked for. `hist` then holds the whole history.
- `lost` – history lines that came and went between two frames during a flood, and were never sent.
- `rows` – only the screen rows that changed. `t` is the row text, trailing blanks trimmed. `r` is the styled runs: `[start, length, fg, bg, attrs]`, with `start`/`length` in **code points of `t`** (a wide character is one code point), not screen columns. `l` is the OSC 8 hyperlinks: `[start, length, url]`, measured the same way (omitted when there are none; history lines carry it too).
- colours – `""` default, `"0"`…`"15"` ANSI palette index (the plugin applies the theme), or `"#rrggbb"`.
- `attrs` – bit mask: 1 bold, 2 faint, 4 italic, 8 blink, 32 reverse, 64 conceal, 128 strikethrough, 256 underline.
- `cur` – cursor position on the screen, `x` in code points of its row. `vis` is false when hidden.
- `alt` – alternate screen active.
- `mouse` – true while the program has asked for mouse events (omitted otherwise).
- `img` – images from `image` events placed since the last frame: `[{"i": iid, "line": n}]`, where `line` counts from the first line of this frame's `hist` through to the screen rows.

Frames are coalesced: at most one every ~16 ms, spaced ~80 ms apart while a program floods output.
