# Patched dependencies

Copies of three upstream modules (MIT, see each LICENSE) with small patches:
performance fixes for bulk terminal output, and a smaller binary. `go.mod` points at them with `replace`.

| Module | Upstream version | Patch |
|---|---|---|
| `github.com/charmbracelet/ultraviolet` | v0.0.0-20260303162955-0b88c25f3fff | `Buffer.DeleteLineArea`: rotate line slices for full-width scrolls instead of copying every cell |
| `github.com/aymanbagabas/go-pty` | v0.2.3 | `ssh*.go` removed: the SSH session support pulled `golang.org/x/crypto/ssh` and `u-root` into the sidecar (~0.8 MB per binary) and is not used |
| `github.com/charmbracelet/x/vt` | v0.1.0 | `Scrollback.Push`: trim the scrollback in bulk instead of on every line; cheap inline test for trailing blank cells; `Total()` / `Epoch()` counters so the plugin can mirror the scrollback incrementally; `MouseTracking()` so the sidecar knows when to pass clicks on; X10 mouse mode sends presses only; OSC 8 URLs containing `;` are kept |

Search for "TermDock patch" (go-pty only has files removed) to find the changes. Tests, docs and examples were
left out of the copies. Drop this folder and the `replace` lines if upstream
fixes these.
