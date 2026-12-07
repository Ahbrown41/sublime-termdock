"""Turns on the notification settings agent CLIs need to signal TermDock."""

import json
import os
import shutil

# Copilot CLI: OS/terminal notifications for attention requests and finished
# turns, preferring terminal-owned OSC 777, plus the bell as a fallback.
COPILOT_SETTINGS = {"notifications": True, "terminalNotifications": True, "beep": True}


def copilot_settings_path():
    return os.path.join(os.path.expanduser("~"), ".copilot", "settings.json")


# Claude Code: a notification with a message, which TermDock reads as OSC 9.
CLAUDE_SETTINGS = {"preferredNotifChannel": "iterm2"}

# Codex: [tui] table of ~/.codex/config.toml.
CODEX_SETTINGS = {"notifications": "true", "notification_method": '"osc9"'}


def claude_settings_path():
    return os.path.join(os.path.expanduser("~"), ".claude", "settings.json")


def codex_config_path():
    return os.path.join(os.path.expanduser("~"), ".codex", "config.toml")


def setup_copilot(path=None, wanted=None):
    return setup_json(path or copilot_settings_path(), COPILOT_SETTINGS if wanted is None else wanted)


def setup_claude(path=None):
    return setup_json(path or claude_settings_path(), CLAUDE_SETTINGS)


def setup_json(path, wanted):
    """Merge the wanted settings into an agent CLI's JSON settings file.

    Returns (path, changed) where changed maps each key that was set to its
    new value. The file is backed up first when it is modified. Raises
    ValueError if the existing file is not a JSON object (e.g. it has
    comments), so nothing the user wrote is ever overwritten.
    """
    data = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        if text.strip():
            try:
                data = json.loads(text)
            except ValueError as exc:
                raise ValueError("%s is not plain JSON (%s); add the settings by hand" % (path, exc))
        if not isinstance(data, dict):
            raise ValueError("%s does not hold a JSON object" % path)
    changed = {key: value for key, value in wanted.items() if data.get(key) != value}
    if changed:
        if os.path.exists(path):
            shutil.copy2(path, path + ".termdock-backup")
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        data.update(changed)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
    return path, changed


def setup_codex(path=None):
    """Set notifications under [tui] in Codex's config.toml, keeping the rest
    of the file as it is. Returns (path, changed) like setup_json."""
    path = path or codex_config_path()
    lines, exists = [], os.path.exists(path)
    if exists:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == "[tui]"), None)
    if start is None:
        end = len(lines)
        lines += ([""] if lines else []) + ["[tui]"]
        start = len(lines) - 1
        end = len(lines)
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    changed = {}
    for key, value in CODEX_SETTINGS.items():
        wanted = "%s = %s" % (key, value)
        found = next((i for i in range(start + 1, end)
                      if lines[i].split("=")[0].strip() == key and "=" in lines[i]), None)
        if found is None:
            at = end
            while at > start + 1 and not lines[at - 1].strip():
                at -= 1     # keep the blank line that separates the next table
            lines.insert(at, wanted)
            end += 1
        elif lines[found].split("=", 1)[1].split("#")[0].strip() != value:
            lines[found] = wanted
        else:
            continue
        changed[key] = value
    if changed:
        if exists:
            shutil.copy2(path, path + ".termdock-backup")
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return path, changed


def setup_all(names=None):
    """Run the setup for each agent: list of (agent, path, changed, error)."""
    steps = (("Copilot CLI", setup_copilot), ("Claude Code", setup_claude), ("Codex", setup_codex))
    results = []
    for name, step in steps:
        if names and name not in names:
            continue
        try:
            path, changed = step()
            results.append((name, path, changed, None))
        except (ValueError, OSError) as exc:
            results.append((name, None, {}, str(exc)))
    return results
