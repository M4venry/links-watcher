"""``links-watcher move``: take a post to another topic.

    links-watcher move MESSAGE [MESSAGE ...] --tier N [--dry-run] [--allow-duplicate]
                       [--allow-design-reference] [--allow-archived]
    links-watcher move MESSAGE ... --topic ID
    links-watcher move MESSAGE --tier N --copy-at COPY | --resend     # after an interrupted run

Telegram cannot move a message between topics, so a move is a copy and a removal:

1. the post's kept text is sent to the target topic as a new message, formatted as ``post``
   formats it, and recorded;
2. only then the original is deleted;
3. if Telegram refuses the deletion (a bot cannot delete a message older than 48 hours, but it
   can edit its own at any age), the original is edited into a one-line note pointing at the new
   message. Either way the original is forgotten in the database, as ``delete`` forgets a post.

Every step is written down in the ``moves`` table before the next one starts, and the record is
kept. So the same command can always be run again: it never sends a second copy, and it finishes
a removal that was interrupted. One case cannot be settled without a person: the connection
failed while the copy was being sent, so nobody knows whether it went out. The rerun then stops
(exit 5) and asks: ``--copy-at COPY`` if the copy is in the topic, ``--resend`` if it is not.

stdout, one line per post: ``moved<TAB>old link<TAB>new link<TAB>deleted|note``, or
``copied<TAB>old link<TAB>new link<TAB>original-remains`` when the copy is out but the original
could not be removed yet. Exit codes are those of the other commands (see ``manage``).
"""

from __future__ import annotations

import argparse
import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass

from . import deadmark, post, relations
from .checker import message_link, normalize_all, says_message_missing
from .manage import EXIT_BY_HAND, Ref, Session, call_api, out, why_refused
from .post import EXIT_NOT_RECORDED, EXIT_OK, EXIT_UNKNOWN, Checked, PostError, TelegramRefused, say
from .store import GENERAL_TOPIC_ID, MessageRef


@dataclass
class Plan:
    """What is left to do for one post: send the copy ('send'), take a copy a person pointed at
    ('adopt'), remove the original ('remove'), or nothing ('done')."""

    ref: Ref
    old_link: str
    step: str
    text: str = ""
    checked: Checked | None = None
    new_id: int | None = None
    outcome: str | None = None
    # What the copy is sent as, when that is not the kept text (a dead mark, lines of relations).
    sent: deadmark.Rendered | None = None
    lines: relations.Block | None = None  # the lines of relations the copy is sent with


def where(topic: int, config: Mapping[str, str]) -> str:
    """A topic in words, for people: 'tier 2' if TIER_TOPICS names it."""
    if topic == GENERAL_TOPIC_ID:
        return "General"
    try:
        tiers = {tid: tier for tier, tid in post.parse_tier_topics(config.get("TIER_TOPICS", "")).items()}
    except PostError:
        tiers = {}
    return f"tier {tiers[topic]}" if topic in tiers else "another topic"


def new_link(session: Session, message_id: int, target: int) -> str:
    return message_link(session.chat_id, None, MessageRef(message_id, None if target == GENERAL_TOPIC_ID else target))


def prepare(session: Session, ref: Ref, target: int, args: argparse.Namespace, config: Mapping[str, str]) -> Plan:
    """Decide what a post needs, from the database alone. Raises if it cannot be moved."""
    store, chat_id, message_id = session.store, session.chat_id, ref.message_id
    move = store.move(chat_id, message_id)
    if move is not None and ref.topic is None:  # once removed, only the move's record knows its topic
        ref = Ref(message_id, move.thread_id)
    old_link = session.link(ref)
    kept = store.post(chat_id, message_id)
    text = kept.text if kept else ""

    def note(line: str) -> None:
        say(f"{old_link}: {line}")

    if move is not None and move.outcome is not None:
        there = new_link(session, move.new_message_id or 0, move.target_topic)
        if move.target_topic != target:
            raise PostError(f"{old_link} was already moved, it is now {there}; move that message instead")
        note(f"already moved to {there}")
        return Plan(ref, old_link, "done", new_id=move.new_message_id, outcome=move.outcome)
    unfinished = move is not None and not (args.resend and move.new_message_id is None)
    if unfinished and move.target_topic != target:
        raise PostError(
            f"{old_link} has an unfinished move to topic {move.target_topic}; "
            "run the command again with that target to finish it"
        )
    if unfinished and move.new_message_id is not None:
        note(f"the copy is already out ({new_link(session, move.new_message_id, target)}); finishing the removal")
        return Plan(ref, old_link, "remove", text, new_id=move.new_message_id)
    if unfinished and args.copy_at is None:
        raise PostError(
            f"an earlier move of {old_link} stopped while its copy was being sent, so the copy may or may not "
            "be in the target topic. Look there: if it is, run again with --copy-at and the copy's link; "
            "if it is not, run again with --resend",
            EXIT_UNKNOWN,
        )
    if not unfinished and args.copy_at is not None:
        raise PostError(f"--copy-at is for a move whose copy may already be out; {old_link} has none")

    if kept is None:
        raise PostError(
            f"no text is kept for {old_link} (only messages posted or edited from this command line have one), "
            "so it cannot be sent again"
        )
    if store.is_archived_post(chat_id, message_id) and not store.has_message(chat_id, message_id):
        raise PostError(f"{old_link} was archived; it is to be deleted, not moved")
    if (session.topic(ref) or GENERAL_TOPIC_ID) == target:
        raise PostError(f"{old_link} is already in that topic")
    if unfinished:  # --copy-at: the checks were made by the run that sent the copy
        copy = session.ref(args.copy_at)
        if copy.message_id == message_id:
            raise PostError("--copy-at names the original itself")
        other = store.post(chat_id, copy.message_id)
        if other is not None and other.text != text:
            raise PostError(f"the message given with --copy-at holds another text than {old_link}")
        return Plan(ref, old_link, "adopt", text, new_id=copy.message_id)
    checked = post.check_text(store, chat_id, target, text, config, args, note, ignoring=message_id)
    if checked.error is not None:
        raise checked.error
    # Refused here if the dead-link mark makes it too long; the lines of relations never do.
    sent, lines = relations.outgoing(store, chat_id, message_id, text)
    if deadmark.outgoing(store, chat_id, message_id, text) != deadmark.plain(text):
        note("marked as a dead link: the copy carries the mark")
    if lines.text:
        note("it has relations: the copy carries their lines, and the other ends are pointed at the copy")
    if sent == deadmark.plain(text):
        sent = None
    return Plan(ref, old_link, "send", text, checked, sent=sent, lines=lines)


def send_copy(session: Session, plan: Plan, target: int) -> None:
    """Step 1: the copy, written down before it is sent and again once it is out."""
    store, chat_id, message_id = session.store, session.chat_id, plan.ref.message_id
    checked = plan.checked
    assert checked is not None
    store.cancel_move(chat_id, message_id)  # --resend: a person said the earlier copy never arrived
    store.start_move(chat_id, message_id, session.topic(plan.ref), target, int(time.time()))
    try:
        sent = plan.sent
        message = post.send_message(
            session.token, chat_id, target, sent.text if sent else checked.text, sent.entities if sent else checked.bold
        )
    except PostError as err:
        if err.code != EXIT_UNKNOWN:  # Telegram is known not to have acted: nothing to remember
            store.cancel_move(chat_id, message_id)
        raise
    plan.new_id = int(message["message_id"])
    try:
        store.set_move_copy(chat_id, message_id, plan.new_id)
        thread_id = post.record(store, chat_id, message, checked.text if plan.sent else None)
        carry_mark(store, chat_id, message_id, plan.new_id)
        if plan.lines is not None:
            relations.remember(store, chat_id, plan.new_id, plan.lines)
    except Exception as err:
        out("copied", plan.old_link, new_link(session, plan.new_id, target), "original-remains")
        raise PostError(
            f"the copy was SENT as message {plan.new_id}, but recording it failed ({type(err).__name__}: {err}); "
            "run the same command again (if it then asks where the copy is, it is the link just printed)",
            EXIT_NOT_RECORDED,
        ) from None
    if thread_id != (None if target == GENERAL_TOPIC_ID else target):
        say(f"warning: asked for topic {target}, but Telegram filed the copy under topic {thread_id}")
    post.late_warnings(store, chat_id, message, checked, lambda line: say(f"{plan.old_link}: {line}"))


def carry_mark(store, chat_id: int, message_id: int, new_id: int) -> None:
    """The copy of a post marked as a dead link is marked too (from the same day); the original's mark goes with it."""
    mark = store.dead(chat_id, message_id)
    if mark is not None and mark.reply_id is None and not mark.sending and store.dead(chat_id, new_id) is None:
        store.save_dead(chat_id, new_id, mark.since)


def record_copy(session: Session, plan: Plan, target: int) -> None:
    """Make sure the copy is in the database: it is not after --copy-at, or if recording failed earlier."""
    store, chat_id = session.store, session.chat_id
    assert plan.new_id is not None
    carry_mark(store, chat_id, plan.ref.message_id, plan.new_id)  # after --copy-at, or a recording that failed
    if store.post(chat_id, plan.new_id) is not None or not plan.text:
        return
    thread_id = None if target == GENERAL_TOPIC_ID else target
    keys, tags = normalize_all(*post.extract_from_text(plan.text))
    now = int(time.time())
    if keys or tags:
        store.save_message(chat_id, plan.new_id, thread_id, keys, tags, now)
    store.save_text(chat_id, plan.new_id, thread_id, plan.text, now)


def remove_original(session: Session, plan: Plan, target: int, config: Mapping[str, str]) -> str | None:
    """Steps 2 and 3: delete the original, or turn it into a note. None if neither worked."""
    chat_id, message_id = session.chat_id, plan.ref.message_id
    assert plan.new_id is not None
    there = new_link(session, plan.new_id, target)
    again = f"the copy is at {there}, the original may or may not be gone; run the same command again"
    try:
        call_api(session.token, "deleteMessage", {"chat_id": chat_id, "message_id": message_id}, unknown=again)
        return "deleted"
    except TelegramRefused as err:
        if says_message_missing(err.description):
            return "deleted"
        say(f"Telegram refused to delete {plan.old_link}: {why_refused(err.description)}")
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": f"Moved to {where(target, config)}: {there}",
        "link_preview_options": {"is_disabled": True},
    }
    try:
        call_api(session.token, "editMessageText", payload, unknown=again)
    except TelegramRefused as err:
        if "not modified" not in err.description.lower():  # "not modified": an earlier run left the note
            say(f"Telegram refused to turn {plan.old_link} into a note as well: {err.description}")
            return None
    say(f"{plan.old_link} now reads: {payload['text']}")
    return "note"


def run(args: argparse.Namespace, config: Mapping[str, str]) -> int:
    session = Session(config)
    try:
        store, chat_id = session.store, session.chat_id
        target = post.resolve_topic(args.tier, args.topic, config)
        refs = session.refs(args.messages)
        if (args.copy_at is not None or args.resend) and len(refs) != 1:
            raise PostError("--copy-at and --resend settle one interrupted move: name that one message")
        plans: list[Plan] = []
        failed: list[PostError] = []
        for ref in refs:
            try:
                plans.append(prepare(session, ref, target, args, config))
            except PostError as err:
                if len(refs) == 1:
                    raise
                say(f"error: {err}")
                failed.append(err)
        if failed:
            raise PostError(f"{len(failed)} of {len(refs)} post(s) cannot be moved; nothing changed", failed[0].code)
        if args.dry_run:
            for plan in plans:
                todo = {
                    "send": "send a copy, then remove the original",
                    "adopt": "take the given message as the copy, then remove the original",
                    "remove": "remove the original (its copy is out)",
                    "done": "nothing (already moved)",
                }[plan.step]
                say(f"dry run: {plan.old_link} to {where(target, config)}: would {todo}")
            say("dry run: nothing sent, nothing changed")
            return EXIT_OK

        checker = session.checker()  # asks Telegram for the chat: a wrong token stops here, before any copy
        sent = 0
        for position, plan in enumerate(plans):
            message_id = plan.ref.message_id
            rest = len(plans) - position - 1
            try:
                if plan.step == "send":
                    if sent:
                        time.sleep(post.BATCH_PAUSE)
                    sent += 1
                    send_copy(session, plan, target)
                elif plan.step == "adopt":
                    assert plan.new_id is not None
                    if not asyncio.run(session.responder.message_exists(chat_id, plan.new_id)):
                        raise PostError(f"the message given with --copy-at does not exist; {plan.old_link} is unchanged")
                    store.set_move_copy(chat_id, message_id, plan.new_id)
                assert plan.new_id is not None
                there = new_link(session, plan.new_id, target)
                if plan.step != "done":
                    try:
                        record_copy(session, plan, target)
                        plan.outcome = remove_original(session, plan, target, config)
                    except PostError:
                        out("copied", plan.old_link, there, "original-remains")
                        raise
                    if plan.outcome is None:
                        out("copied", plan.old_link, there, "original-remains")
                        say(f"delete {plan.old_link} by hand, then run the same command again")
                        if rest:
                            say(f"{rest} more post(s) were not attempted")
                        return EXIT_BY_HAND
                    store.finish_move(chat_id, message_id, plan.outcome)
                out("moved", plan.old_link, there, plan.outcome or "")
                # Out of the live data, the way the bot forgets a post it finds deleted.
                if store.has_message(chat_id, message_id) or store.post(chat_id, message_id):
                    asyncio.run(checker.forget(message_id))
                # The copy has another number: the posts that name this one are pointed at it. (A
                # copy a person pointed at with --copy-at gets its own lines here as well.)
                relations.refresh_around(store, session.token, chat_id, plan.new_id)
            except PostError:
                if rest:
                    say(f"{rest} more post(s) were not attempted; the same command can be run again")
                raise
        return EXIT_OK
    finally:
        session.close()
