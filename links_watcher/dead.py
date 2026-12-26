"""``links-watcher dead`` and ``alive``: mark a post whose page is gone, and take the mark off.

    links-watcher dead MESSAGE [MESSAGE ...] --since YYYY-MM-DD [--dry-run]
    links-watcher dead MESSAGE --since YYYY-MM-DD --reply-at REPLY | --resend      # after an interrupted run
    links-watcher dead --list
    links-watcher alive MESSAGE [MESSAGE ...] [--dry-run]

A post the bot sent is edited. Its title (without the score) and its first address are struck
through, and a line goes under the last address::

    ~~Title~~ — 4/5
    ~~https://example.com/page~~
    **Dead link** since 27 December 2026.

A message the bot did not send cannot be edited: the bot answers it with a silent reply, ``Dead
link since 27 December 2026.``, in the same topic.

The mark is a record of its own (table ``dead_links``: the message, the day, the reply's id). The
kept text of a post stays the unmarked text, so everything that reads it (``show``, ``find``, the
hashtags, the links, the duplicate check, the archive) is unaware of the mark. ``edit`` and
``move`` send the marked form again (see ``manage`` and ``move``); ``delete``, ``archive`` and
``check`` forget the mark with the post, and the reply with it where Telegram allows.

Both commands can always be run again. ``dead`` with the day it already has changes nothing; a
post edited at Telegram whose record was not written (exit 4) is put right by the same command.
The one thing that cannot be settled without a person: the connection failed while a *reply* was
being sent (exit 5), so nobody knows whether it is there. The rerun stops and asks: ``--reply-at
REPLY`` if the reply is there, ``--resend`` if it is not. Exit codes are those of the other
commands (see ``manage``); ``alive`` ends with 8 when the reply it should delete is too old for
Telegram: the reply is then edited to ``This link works again.``, and someone deletes it by hand.
"""

from __future__ import annotations

import argparse
import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from . import post, relations
from .checker import says_message_missing
from .manage import CALL_PAUSE, EXIT_BY_HAND, Ref, Session, call_api, out, why_refused
from .deadmark import WORKS_AGAIN_TEXT, Rendered, day_text, dead_line, describe, first_address, mark_text, parse_day, plain
from .post import EXIT_NOT_RECORDED, EXIT_OK, EXIT_UNKNOWN, PostError, TelegramRefused, say
from .store import GENERAL_TOPIC_ID, Dead

# --- the plan ------------------------------------------------------------


@dataclass
class Plan:
    """What is left to do for one message: ``edit`` the post, ``send`` the reply, ``edit-reply``,
    ``adopt`` a reply a person pointed at, or nothing (``unchanged``)."""

    ref: Ref
    link: str
    action: str
    day: date
    topic: int
    mark: Dead | None
    rendered: Rendered | None = None
    reply_id: int | None = None
    lines: relations.Block | None = None  # the lines of relations ``rendered`` ends in


def prepare(session: Session, ref: Ref, day: date, args: argparse.Namespace) -> Plan:
    """Decide what a message needs, from the database alone. Raises if it cannot be marked."""
    store, chat_id, message_id = session.store, session.chat_id, ref.message_id
    link = session.link(ref)
    kept = store.post(chat_id, message_id)
    if kept is None and not store.has_message(chat_id, message_id):
        raise PostError(
            f"{link} is not tracked (the database holds no link of it and no text); "
            "only a post the database knows can be marked"
        )
    topic = session.topic(ref) or GENERAL_TOPIC_ID
    mark = store.dead(chat_id, message_id)
    settling = args.reply_at is not None or args.resend
    iso = day.isoformat()
    if kept is not None:  # a post the bot sent: edited
        if settling:
            raise PostError(f"--reply-at and --resend are for a message the bot replies to; {link} is edited instead")
        # With its lines of relations under it: they stay on a marked post.
        rendered, lines = relations.compose(store, chat_id, message_id, mark_text(kept.text, day))
        if mark is not None and mark.since == iso:
            return Plan(ref, link, "unchanged", day, topic, mark)
        return Plan(ref, link, "edit", day, topic, mark, rendered, lines=lines)
    # A message the bot did not send: a silent reply under it.
    if mark is not None and mark.sending:
        if args.reply_at is not None:
            reply = session.ref(args.reply_at)
            if reply.message_id == message_id:
                raise PostError("--reply-at names the marked message itself")
            return Plan(ref, link, "adopt", day, topic, mark, reply_id=reply.message_id)
        if not args.resend:
            raise PostError(
                f"an earlier run stopped while its reply under {link} was being sent, so the reply may or may "
                "not be there. Look under the message: if it is, run again with --reply-at and the reply's "
                "link; if it is not, run again with --resend",
                EXIT_UNKNOWN,
            )
        return Plan(ref, link, "send", day, topic, mark)
    if settling:
        raise PostError(f"nothing to settle: no earlier run stopped while sending a reply under {link}")
    if mark is not None:
        if mark.since == iso:
            return Plan(ref, link, "unchanged", day, topic, mark, reply_id=mark.reply_id)
        return Plan(ref, link, "edit-reply", day, topic, mark, reply_id=mark.reply_id)
    return Plan(ref, link, "send", day, topic, mark)


def record_failed(what: str, err: Exception, again: str) -> PostError:
    return PostError(f"{what}, but recording it failed ({type(err).__name__}: {err}); {again}", EXIT_NOT_RECORDED)


def apply(session: Session, plan: Plan) -> None:
    """Make the plan true at Telegram, then in the database, and print the result line."""
    store, chat_id, message_id = session.store, session.chat_id, plan.ref.message_id
    iso, link = plan.day.isoformat(), plan.link
    again = "run the same command again to record it"
    if plan.action == "unchanged":
        say(f"{link} is already marked dead since {day_text(plan.day)}; nothing changed")
        out("unchanged", link, iso)
        return
    state = "updated" if plan.mark is not None else "marked"
    if plan.action == "edit":
        assert plan.rendered is not None
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": plan.rendered.text,
            "link_preview_options": {"is_disabled": True},
            "entities": plan.rendered.entities,
        }
        try:
            call_api(session.token, "editMessageText", payload, unknown="the post may or may not have been edited")
        except TelegramRefused as err:
            if "not modified" not in err.description.lower():
                raise PostError(f"Telegram refused the edit: {err.description}; nothing changed") from None
            say("Telegram says the post already reads like this; recording it")
        try:
            store.save_dead(chat_id, message_id, iso)
            if plan.lines is not None:
                relations.remember(store, chat_id, message_id, plan.lines)
        except Exception as err:
            raise record_failed(f"EDITED message {message_id}", err, again) from None
        out(state, link, iso, "edited")
        renamed(session, message_id)
        return
    reply_id = plan.reply_id
    if plan.action == "edit-reply":
        payload = {
            "chat_id": chat_id,
            "message_id": reply_id,
            "text": dead_line(plan.day),
            "link_preview_options": {"is_disabled": True},
        }
        try:
            call_api(session.token, "editMessageText", payload, unknown="the reply may or may not have been edited")
        except TelegramRefused as err:
            if says_message_missing(err.description):  # somebody deleted the reply: say it again
                say(f"the reply {reply_id} is gone; sending a new one")
                plan.action = "send"
            elif "not modified" not in err.description.lower():
                raise PostError(f"Telegram refused to edit the reply: {err.description}; nothing changed") from None
    if plan.action == "send":
        text = dead_line(plan.day)
        assert not any(post.extract_from_text(text)), "the reply must hold no link and no hashtag"
        store.save_dead(chat_id, message_id, iso, None, sending=True)  # written down before it is sent
        try:
            message = post.send_message(session.token, chat_id, plan.topic, text, reply_to=message_id, silent=True)
        except PostError as err:
            if err.code != EXIT_UNKNOWN:  # Telegram is known not to have acted: nothing to remember
                store.delete_dead(chat_id, message_id)
                if isinstance(err, TelegramRefused) and says_message_missing(err.description):
                    say(f"{link} seems to be gone; links-watcher check {message_id} forgets it")
            raise
        reply_id = int(message["message_id"])
    elif plan.action == "adopt":
        assert reply_id is not None
        if not asyncio.run(session.responder.message_exists(chat_id, reply_id)):
            raise PostError(f"the message given with --reply-at does not exist; {link} is unchanged")
    try:
        assert reply_id is not None
        store.save_dead(chat_id, message_id, iso, reply_id)
    except Exception as err:
        out(state, link, iso, "reply", str(reply_id))
        raise record_failed(
            f"the reply was SENT as message {reply_id}",
            err,
            f"run the same command again with --reply-at {reply_id}",
        ) from None
    out(state, link, iso, "reply", str(reply_id))
    renamed(session, message_id)


def renamed(session: Session, message_id: int) -> None:
    """A post's mark changed: the posts that name it in a line of relations show the name anew
    (struck through while it is marked)."""
    store, chat_id = session.store, session.chat_id
    relations.refresh(store, session.token, chat_id, relations.neighbours(store, chat_id, message_id))


def run_dead(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    if args.list:
        return list_dead(config)
    day = parse_day(args.since)
    session = Session(config)
    try:
        refs = session.refs(args.messages)
        if (args.reply_at is not None or args.resend) and len(refs) != 1:
            raise PostError("--reply-at and --resend settle one interrupted reply: name that one message")
        plans: list[Plan] = []
        failed: list[PostError] = []
        for ref in refs:
            try:
                plans.append(prepare(session, ref, day, args))
            except PostError as err:
                if len(refs) == 1:
                    raise
                say(f"error: {err}")
                failed.append(err)
        if failed:
            raise PostError(f"{len(failed)} of {len(refs)} post(s) cannot be marked; nothing changed", failed[0].code)
        if args.dry_run:
            for plan in plans:
                if plan.action == "unchanged":
                    say(f"dry run: {plan.link} is already marked dead since {day_text(day)}: nothing would change")
                elif plan.rendered is not None:
                    say(f"dry run: would edit {plan.link} to read:")
                    for line in describe(plan.rendered):
                        say(line)
                else:
                    todo = {
                        "send": "send a silent reply under it",
                        "edit-reply": "edit its reply",
                        "adopt": "take the given message as its reply",
                    }[plan.action]
                    say(f"dry run: {plan.link}: would {todo}, reading: {dead_line(day)}")
            say("dry run: nothing sent, nothing changed, nothing recorded")
            return EXIT_OK
        paused = False
        for position, plan in enumerate(plans):
            if paused and plan.action != "unchanged":
                time.sleep(CALL_PAUSE)
            paused = paused or plan.action != "unchanged"
            try:
                apply(session, plan)
            except PostError:
                if rest := len(plans) - position - 1:
                    say(f"{rest} more post(s) were not attempted; the same command can be run again")
                raise
        return EXIT_OK
    finally:
        session.close()


# --- the list ------------------------------------------------------------


def list_dead(config: Mapping[str, str]) -> int:
    """One line per marked post, the oldest mark first: id, topic, day, first address, reply id."""
    session = Session(config, online=False)
    try:
        store, chat_id = session.store, session.chat_id
        waiting = 0
        for message_id, mark in store.dead_posts(chat_id):
            if mark.sending:  # a reply that may or may not be out: not a mark until settled
                waiting += 1
                continue
            topic = session.topic(Ref(message_id)) or GENERAL_TOPIC_ID
            kept = store.post(chat_id, message_id)
            address = first_address(kept.text) if kept else None  # as the post shows it: the title may look like one
            if address is None:
                links = list(store.message_raw_links(chat_id, message_id).values())
                address = links[0] if links else "-"
            fields = [str(message_id), "general" if topic == GENERAL_TOPIC_ID else str(topic), mark.since, address]
            if mark.reply_id is not None:
                fields.append(str(mark.reply_id))
            out(*fields)
        if waiting:
            say(f"{waiting} reply(ies) were being sent when a run stopped and are not listed; run that dead command again")
        return EXIT_OK
    finally:
        session.close()


# --- alive ---------------------------------------------------------------


def take_off(session: Session, ref: Ref, args: argparse.Namespace) -> tuple[str, int]:
    """Take one mark off. Returns (state for stdout, exit code)."""
    store, chat_id, message_id = session.store, session.chat_id, ref.message_id
    link = session.link(ref)
    mark = store.dead(chat_id, message_id)
    if mark is None:
        say(f"{link} is not marked dead; nothing changed")
        return "not-marked", EXIT_OK
    kept = store.post(chat_id, message_id)
    if mark.sending:
        raise PostError(
            f"an earlier run stopped while its reply under {link} was being sent, so the reply may or may not "
            f"be there; settle that first: links-watcher dead {message_id} --since {mark.since} "
            "--reply-at REPLY (it is there) or --resend (it is not)",
            EXIT_UNKNOWN,
        )
    if mark.reply_id is None:  # a post the bot sent: back to exactly what it was
        if kept is None:
            raise PostError(f"no text is kept for {link}, so it cannot be put back; nothing changed")
        shown, lines = relations.compose(store, chat_id, message_id, plain(kept.text))  # its lines of relations stay
        if args.dry_run:
            say(f"dry run: would edit {link} back to read:")
            for line in describe(shown):
                say(line)
            return "dry-run", EXIT_OK
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": shown.text,
            "link_preview_options": {"is_disabled": True},
        }
        if shown.entities:
            payload["entities"] = shown.entities
        try:
            call_api(session.token, "editMessageText", payload, unknown="the post may or may not have been edited")
        except TelegramRefused as err:
            if "not modified" not in err.description.lower():
                raise PostError(f"Telegram refused the edit: {err.description}; nothing changed") from None
            say("Telegram says the post already reads like this; recording it")
        try:
            store.delete_dead(chat_id, message_id)
            relations.remember(store, chat_id, message_id, lines)
        except Exception as err:
            raise record_failed(f"EDITED message {message_id}", err, "run the same command again") from None
        return "restored", EXIT_OK
    # A message the bot did not send: its reply goes.
    reply = mark.reply_id
    if args.dry_run:
        say(f"dry run: would delete the reply {reply} under {link} (if Telegram refuses: edit it to read: {WORKS_AGAIN_TEXT})")
        return "dry-run", EXIT_OK
    try:
        call_api(
            session.token,
            "deleteMessage",
            {"chat_id": chat_id, "message_id": reply},
            unknown=f"the reply {reply} may or may not have been deleted",
        )
        state = "reply-deleted"
    except TelegramRefused as err:
        if says_message_missing(err.description):
            say(f"the reply {reply} was already gone")
            state = "reply-gone"
        else:
            say(f"Telegram refused to delete the reply {reply} under {link}: {why_refused(err.description)}")
            payload = {
                "chat_id": chat_id,
                "message_id": reply,
                "text": WORKS_AGAIN_TEXT,
                "link_preview_options": {"is_disabled": True},
            }
            try:
                call_api(session.token, "editMessageText", payload, unknown=f"the reply {reply} may or may not read {WORKS_AGAIN_TEXT!r}")
            except TelegramRefused as edit_err:
                if "not modified" not in edit_err.description.lower():  # "not modified": an earlier run did it
                    say(f"Telegram refused to edit the reply as well: {edit_err.description}")
                    say(f"the mark stays; delete the reply {reply} by hand, then run the same command again")
                    return "refused", EXIT_BY_HAND
            state = "reply-edited"
    try:
        store.delete_dead(chat_id, message_id)
    except Exception as err:
        raise record_failed(f"the reply {reply} was dealt with", err, "run the same command again") from None
    if state == "reply-edited":
        say(f"the reply now reads: {WORKS_AGAIN_TEXT}; it is too old to delete: delete it by hand")
        return state, EXIT_BY_HAND
    return state, EXIT_OK


def run_alive(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    session = Session(config)
    try:
        refs = session.refs(args.messages)
        code = EXIT_OK
        acted = False
        for position, ref in enumerate(refs):
            if acted:
                time.sleep(CALL_PAUSE)
            link = session.link(ref)
            try:
                state, result = take_off(session, ref, args)
            except PostError:
                if rest := len(refs) - position - 1:
                    say(f"{rest} more post(s) were not attempted; the same command can be run again")
                raise
            acted = state not in ("not-marked", "dry-run")
            if state in ("not-marked", "refused"):
                out(state, link)
            elif state != "dry-run":
                out("alive", link, state)
                renamed(session, ref.message_id)
            code = code or result
        if args.dry_run:
            say("dry run: nothing sent, nothing changed, nothing recorded")
        return code
    finally:
        session.close()
