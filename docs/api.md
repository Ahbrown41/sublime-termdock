# Builds and the plugin API

TermDock's window commands can run builds in a terminal tab and let other plugins, key bindings and macros open, drive and close terminals. They are ordinary Sublime commands: call them with `window.run_command(name, args)`.

Tabs can carry a **tag**, a name you choose, so you can find them again: send text to them, close them, or open one only if it is not already running.

## Build systems: `termdock_exec`

Use TermDock as a build system's target to run the build in a terminal tab instead of Sublime's output panel. Programs see a real terminal, so colours, progress bars and prompts work.

```json
{
	"target": "termdock_exec",
	"cancel": { "kill": true },
	"shell_cmd": "make test",
	"file_regex": "^(..[^:\n]*):([0-9]+):?([0-9]+)?:? (.*)$",
	"working_dir": "$folder"
}
```

| Argument | Meaning |
|---|---|
| `shell_cmd` | Command line, run by `bash -l -c` on macOS, `bash -c` on Linux (`/bin/sh -c` without bash), `cmd.exe /d /c` on Windows. |
| `cmd` | argv list, run directly (a string is treated as `shell_cmd`). |
| `working_dir` | Directory to run in. Default: the project folder, as for new terminals. |
| `env` | Extra environment variables; `$VAR` references are expanded. |
| `path` | Replaces `PATH`; `$PATH` is expanded. |
| `file_regex`, `line_regex` | As in Sublime's exec. Set on the panel while the build's tab is shown, so **next/previous result** (F4 / shift+F4) can jump to errors. Paths are relative to `working_dir`. |
| `tab` | Name of the tab, default `"Build"`. Builds with different names get their own tabs. |
| `reuse` | Run again in the same tab, replacing the last run (default `true`); `false` opens a new tab each time. |
| `focus` | Give the terminal keyboard focus (default `false`, so you keep typing in the editor). |
| `kill` | Stop the running build in that tab. **Build: Cancel** sends this when the build system has `"cancel": {"kill": true}`. |

The build tab stays open when the build ends, with `✓` or `✗ <code>` after its name, and the status bar says how it went. If you are not looking at the terminal the tab gets the orange attention dot. Other `exec` arguments (`encoding`, `syntax`, `quiet`, `word_wrap`) are accepted and ignored.

## `termdock_open`

Open a terminal tab.

```python
window.run_command("termdock_open", {"cmd": ["python3", "-q"], "tag": "repl", "title": "Python"})
```

| Argument | Meaning |
|---|---|
| `cmd` / `shell_cmd` | Command to run, as for `termdock_exec`. Without either, a profile's shell starts. |
| `profile` | Name of a profile to start (default: the default profile). |
| `cwd` | Directory to start in. Default: the profile's `cwd`, else as `start_directory` says. |
| `env` | Environment variables, added to the settings' and the profile's. |
| `title` | Tab name. |
| `tag` | Tag for the tab. |
| `reuse` | With a `tag`: if a tab with that tag is still running, show it instead of opening another (default `true`). |
| `focus` | Give the terminal keyboard focus (default `true`). |

## `termdock_send`

Send text to a terminal, as if pasted or typed.

```python
window.run_command("termdock_send", {"tag": "repl", "text": "print(6 * 7)", "enter": True})
```

| Argument | Meaning |
|---|---|
| `text` | What to send. |
| `tag` | Which tab (default: the active one). |
| `paste` | Send as a paste (default `true`): bracketed when the program asks for it, so shells and editors do not run or auto-indent it line by line. `false` sends it as typed keystrokes. |
| `enter` | Press Enter afterwards (default `false`). |
| `show` | Show the panel and switch to the tab (default `false`). |

Text sent right after `termdock_open` is delivered once the program has started.

## `termdock_close`

Close the active terminal, or the one with `tag`. A tab closed by tag is not confirmed (`confirm_close` only applies to the user's own closes).

## Example: run the current test file from a plugin

```python
import sublime_plugin


class RunTestFileCommand(sublime_plugin.WindowCommand):
    def run(self):
        path = self.window.active_view().file_name()
        if path:
            self.window.run_command("termdock_exec", {
                "cmd": ["pytest", "-q", path],
                "tab": "Tests",
                "file_regex": r"^(.*?):([0-9]+):",
            })
```
