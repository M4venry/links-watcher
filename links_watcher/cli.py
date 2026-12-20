"""The ``links-watcher`` command: runs the bot, or one of the commands that work beside it."""

from __future__ import annotations

import sys

USAGE = """usage: links-watcher                  run the bot (long polling)
       links-watcher post ...         publish a message, or a batch of them, into a topic as the bot
       links-watcher edit ...         replace the text of a message the bot sent
       links-watcher show ...         print the kept text of a message
       links-watcher delete ...       delete posts and forget them
       links-watcher move ...         move posts to another topic
       links-watcher archive ...      archive posts, like /archive
       links-watcher unarchive ...    make archived links free again, like /unarchive
       links-watcher check ...        confirm posts still exist; forget the deleted ones
       links-watcher find ...         look a link or a hashtag up in the database
       links-watcher dead ...         mark posts whose page is gone (or list them with --list)
       links-watcher alive ...        take the dead-link mark off
       (each command explains itself with -h)"""


MANAGE = ("edit", "show", "delete", "move", "archive", "unarchive", "check", "find", "dead", "alive")


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        from .bot import main as run_bot  # imported late: the commands must not load the whole bot

        run_bot()
    elif argv[0] == "post":
        from .post import main as post

        sys.exit(post(argv[1:]))
    elif argv[0] in MANAGE:
        from .manage import main as manage

        sys.exit(manage(argv[0], argv[1:]))
    elif argv[0] in ("-h", "--help"):
        print(USAGE)
    else:
        print(f"links-watcher: unknown command {argv[0]!r}\n{USAGE}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
