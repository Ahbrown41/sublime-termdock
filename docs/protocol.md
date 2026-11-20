# Sidecar protocol

`termdockd` reads requests on stdin and writes events on stdout, one JSON object per line (UTF-8). It exits, killing all sessions, when stdin closes.

## Requests

Every request has `op` and a session `id` chosen by the plugin.

| op | fields | effect |
|---|---|---|
| `spawn` | `cmd` (argv), `env` (map), `cwd`, `cols`, `rows`, `scrollback` | start a program on a new PTY |
| `text` | `text` | send literal text (typed characters) |
| `key` | `key`, `mods` (`ctrl`/`alt`/`shift`) | send a named key (`enter`, `up`, `f5`, …) or a single character with modifiers; encoded for the terminal's current modes |
| `paste` | `text` | paste, bracketed when the program asked for it |
| `resize` | `cols`, `rows` | resize the PTY and grid; the next frame carries every row |
| `scroll` | `delta` (lines, + is back) or `to` (absolute offset, 0 = live), `wheel` | move the viewport through the scrollback. On the alternate screen there is none: with `wheel` true the lines become up/down arrow keys, otherwise it is ignored |
| `cwd` | | reply with a `cwd` event (`asked: true`) giving the program's working directory (Linux, macOS; empty elsewhere) |
| `refresh` | | make the next frame carry every row |
| `dump` | | reply with a `dump` event holding scrollback + screen as plain text |
| `kill` | | kill the program |

Any input (`text`, `key`, `paste`) snaps the viewport back to the live screen.

## Events

| ev | fields | meaning |
|---|---|---|
| `hello` | `version` | sent once at start |
| `frame` | see below | rows that changed since the last frame |
| `title` | `title` | the program set the window title |
| `cwd` | `cwd`, `asked` | the shell reported its directory (OSC 7, a `file://` URL), or the reply to a `cwd` request (a path, `asked: true`) |
| `bell` | | BEL |
| `dump` | `text` | reply to `dump` |
| `exit` | `code` | the program ended; the session is gone |
| `error` | `msg` | a request failed |

### frame

```json
{"ev":"frame","id":"s1","n":24,
 "rows":[{"y":3,"t":"$ ls --color","r":[[2,2,"2","",1]]}],
 "cur":{"x":12,"y":3,"vis":true},
 "sb":120,"off":0,"alt":false}
```

- `n` – grid height. A change means the grid was resized.
- `rows` – only the rows that changed. `t` is the row text, trailing blanks trimmed. `r` is the styled runs: `[start, length, fg, bg, attrs]`, with `start`/`length` in **code points of `t`** (a wide character is one code point), not screen columns.
- colours – `""` default, `"0"`…`"15"` ANSI palette index (the plugin applies the theme), or `"#rrggbb"`.
- `attrs` – bit mask: 1 bold, 2 faint, 4 italic, 8 blink, 32 reverse, 64 conceal, 128 strikethrough, 256 underline.
- `cur` – cursor position, `x` in code points of its row. `vis` is false when hidden or scrolled out of view.
- `sb` / `off` – scrollback length and how far the viewport is scrolled back. `alt` – alternate screen active.

Frames are coalesced: at most one every ~16 ms under sustained output.
