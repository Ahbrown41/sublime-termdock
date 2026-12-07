#!/usr/bin/env python3
"""Turns on the agent CLI settings TermDock listens for. Run: make agents"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from termdock_lib import agents  # noqa: E402


def main():
    failed = False
    for name, path, changed, error in agents.setup_all():
        if error:
            failed = True
            print("%s: %s" % (name, error))
        elif changed:
            print("%s: updated %s (%s)" % (name, path, ", ".join(sorted(changed))))
        else:
            print("%s: %s already has the settings" % (name, path))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
