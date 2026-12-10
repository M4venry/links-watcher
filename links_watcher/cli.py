"""The ``links-watcher`` command: runs the bot, or ``links-watcher post ...`` publishes a message."""

from __future__ import annotations

import sys

USAGE = """usage: links-watcher             run the bot (long polling)
       links-watcher post ...    publish a message into a topic as the bot (see: links-watcher post -h)"""


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        from .bot import main as run_bot  # imported late: posting must not load the whole bot

        run_bot()
    elif argv[0] == "post":
        from .post import main as post

        sys.exit(post(argv[1:]))
    elif argv[0] in ("-h", "--help"):
        print(USAGE)
    else:
        print(f"links-watcher: unknown command {argv[0]!r}\n{USAGE}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
