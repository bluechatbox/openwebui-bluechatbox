"""The BlueChatBox side: receiving messages and events, typing dots, live replies, files, side chats, task cards.

The Open WebUI side is in bridge.py. The code here is shared with BlueChatBox's plugins for other agents.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from . import commands as commands_mod
from . import e2e as e2e_mod
from .client import (
    DEFAULT_BASE,
    BcbAuthError,
    BcbClient,
    BcbError,
    BcbRemovedError,
    confirm_removed,
    forget_agent,
    save_state,
    state_dir,
)
from .groups import Groups, is_limit_error
from .text import (
    MAX_MESSAGE_LENGTH,
    SILENT,
    bcb_bullets,
    cut,
    is_allowed_attachment_url,
    message_id,
    opening_words,
    parse_attachments,
    safe_name,
    split_text,
)

POLL_SECONDS = 25
RECONNECT_BACKOFF = [1, 2, 5, 10, 30, 60]
AUTH_TRIES = 6  # refused sign-ins in a row before giving up (about 50 seconds)
MAX_OUT_BYTES = 10 * 1024 * 1024  # send_file data_base64 limit
MAX_IN_BYTES = 20 * 1024 * 1024
TYPING_REFRESH_SECONDS = 8.0
TYPING_MAX_SECONDS = 15 * 60
# Each edit of a streamed reply is stored in the chat, so edits are spaced out; the last one always goes through.
STREAM_EDIT_SECONDS = 1.5
EDIT_RETRY_DELAYS = (1.5, 4.0)
TASK_CARD_AFTER_SECONDS = 20
TASK_UPDATE_SECONDS = 5
PLAIN_SKIP_NOTICE = (
    "A message here arrived without encryption, so I didn't read it. If it was yours "
    "(sent just before encryption was turned on), please send it again."
)
# What the owner does in the app that reaches the agent as events. In an encrypted chat with the owner these
# count only when the owner's device sent them encrypted ("owner.action").
OWNER_ACTIONS = ("task.stop", "chat.deleted", "chat.cleared", "settings.changed", "reaction", "job.pause", "job.resume", "job.delete")


class _Log:
    """The logging module, with "{}" in messages."""

    def __init__(self, name: str) -> None:
        self._l = logging.getLogger(name)

    def __getattr__(self, level: str) -> Any:
        f = getattr(self._l, level)

        def write(msg: str, *a: Any) -> None:
            f("%s", ("BlueChatBox: " + msg).format(*a) if a else "BlueChatBox: " + msg)

        return write


def _transient(e: Exception) -> bool:
    """A failure worth retrying: a network error, a timeout, or the server busy (5xx)."""
    if isinstance(e, httpx.TransportError):
        return True
    return bool(re.search(r"timeout|timed out|\((?:500|502|503|504)\)|upstream|temporarily", str(e).lower()))


def _maybe_silent(text: str) -> bool:
    t = text.strip().upper().replace(" ", "_")
    return bool(t) and any(w.startswith(t) for w in ("[SILENT]", "SILENT", "[NO_REPLY]", "NO_REPLY"))


def _messages(r: Any) -> list[dict[str, Any]]:
    if isinstance(r, list):
        return r
    return list((r or {}).get("messages") or []) if isinstance(r, dict) else []


def _iso(ms: int | None) -> str | None:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat() if ms else None


class Base:
    def __init__(self, state: dict[str, Any]):
        self.logger = _Log("open_webui_bluechatbox")
        self._state: dict[str, Any] | None = state
        self._running = False
        self._client: BcbClient | None = None
        self._e2e: e2e_mod.E2e | None = None
        self._dl: httpx.AsyncClient | None = None
        self._cursor: dict[str, int] = {}
        self._seen: dict[str, float] = {}
        self._typing: dict[str, asyncio.Task[None]] = {}
        self._status: dict[str, str] = {}
        self._raw_chats: list[dict[str, Any]] = []  # the owner's chats as last listed (see E2e.restore_sides)
        self._streams: dict[str, dict[str, Any]] = {}  # chat -> {"chat", "mid", "text", "shown", "at"}
        self._plain_skips: dict[str, float] = {}
        self._resync_busy = False
        self._resynced: set[str] = set()
        self._background: set[asyncio.Task[Any]] = set()
        self._side_on = False
        self._new_chats_mode = "off"
        self._chats: dict[str, dict[str, Any]] = {}
        self._tasks_on = False
        self._runs: dict[str, dict[str, Any]] = {}  # chat -> the answer being written there (owner chats)
        self._notes: dict[str, list[str]] = {}  # chat -> notes for the model's next answer there
        self._last_inbound: dict[str, str] = {}
        self._reply_to: dict[str, str] = {}  # group -> the message the next post there answers
        self._groups = Groups()
        self._commands = commands_mod.Reporter()
        self._commands_at = 0.0
        self._replaying: set[str] = set()

    # filled in by bridge.py
    async def _take_message(self, m: dict[str, Any], cid: str, mid: str) -> None:
        raise NotImplementedError

    async def _stop_task(self, card_id: str, task_id: str) -> None:
        raise NotImplementedError

    async def _reset_chat(self, chat: str) -> None:
        raise NotImplementedError

    async def _job_event(self, kind: str, job_id: str, move_to: Any) -> None:
        raise NotImplementedError

    async def _pause_jobs_of(self, chat: str) -> None:
        raise NotImplementedError

    def _removed_by_owner(self) -> BcbAuthError:
        """The owner removed this agent in BlueChatBox: forget its sign-in; service.py then connects a new one."""
        state = self._state or {}
        forget_agent(state)
        self._running = False
        return BcbRemovedError(f"\"{state.get('agent_name') or 'This agent'}\" was removed in BlueChatBox.")

    def _main(self) -> str:
        return str((self._state or {}).get("owner_chat_id") or "")

    def _is_owner_chat(self, cid: str) -> bool:
        return bool(cid) and (cid == self._main() or (self._side_on and cid in self._chats))

    def _is_side_chat(self, cid: str) -> bool:
        return bool(cid) and cid != self._main() and self._side_on and cid in self._chats

    def _save(self, state: dict[str, Any]) -> None:
        try:
            save_state(state)
        except OSError as e:
            self.logger.warning("Could not save BlueChatBox state: {}", e)

    def _spawn(self, coro: Any) -> None:
        t = asyncio.ensure_future(coro)
        self._background.add(t)
        t.add_done_callback(self._background.discard)

    async def _start_e2e(self) -> None:
        """Encryption with the owner (when their account has it): it encrypts and decrypts under
        BcbClient.call, so the rest of the channel is unchanged."""
        if not self._client:
            return
        e = e2e_mod.E2e(self._client, self._state, state_dir() / "e2e", self._save)
        e.is_pair_chat = self._is_owner_chat

        def ready() -> None:  # encryption became ready later (E2e retries in the background)
            self._e2e = e
            self._schedule_resync()

        def devices_added() -> None:  # the owner's new phone or browser can't open what was encrypted before it joined
            self._commands.dirty = True
            self._spawn(self._resend_titles())

        e.on_ready = ready
        e.on_devices_added = devices_added
        self._client.e2e = e  # the guard is in from the start, whether or not encryption starts
        try:
            if not await e.start():
                return
        except Exception as ex:
            self.logger.warning("e2e: {}", ex)
            return
        self._e2e = e
        self._schedule_resync()

    def _schedule_resync(self, items: Any = None) -> None:
        if self._client and self._client.e2e:  # a switch happened: the next send asks the server
            self._client.e2e.forget()
        if self._e2e and not self._resync_busy:
            self._spawn(self._resync(items if isinstance(items, list) else None))

    async def _resync(self, items: list[dict[str, Any]] | None = None) -> None:
        """After the owner switches encryption on or off, send again what's still live in the new mode: the
        side-chat titles and the cards of running tasks; then tell the server it's done."""
        e = self._e2e
        if not e or self._resync_busy:
            return
        self._resync_busy = True
        try:
            for it in items or await e.resync_pending():
                key = f"{it.get('chat_id')}|{it.get('since') or ''}"
                if key in self._resynced:
                    continue
                if not await e.prepare_resync():
                    continue  # not in the new group yet: the owner's app adds us; tried again later
                if self._side_on:
                    held = {cid: str(c["title"]) for cid, c in self._chats.items() if not c.get("is_main") and c.get("title")}
                    await self._refresh_chats()
                    if it.get("on"):
                        for cid, c in self._chats.items():
                            if c.get("is_main") or (c.get("title") and e.title_ok(c)):
                                continue
                            t = held.get(cid) or e.kept_title(cid)
                            if t:
                                c["title"] = t
                    await self._resend_titles()
                    if it.get("on") and await e.restore_sides(self._raw_chats):
                        await self._refresh_chats()
                for r in list(self._runs.values()):
                    if r.get("card") and not r.get("state"):
                        await self._edit_card(r, "running", strict=True)
                self._commands.dirty = True
                await e.resync_done(str(it.get("chat_id")), str(it["since"]) if it.get("since") else None)
                self._resynced.add(key)
                self.logger.info("Encryption switched {}", "on" if it.get("on") else "off")
        except Exception as ex:
            self.logger.warning("e2e resync: {}", ex)
        finally:
            self._resync_busy = False

    async def _resend_titles(self) -> None:
        for cid, c in list(self._chats.items()):
            if c.get("is_main") or not c.get("title"):
                continue
            with suppress(Exception):
                await self._client.call("set_chat_title", {"chat_id": cid, "title": str(c["title"])[:60]})

    def _side(self) -> dict[str, Any]:
        """Side-chat notes kept with the agent's state: context still to give the agent, chats the owner renamed
        or that were titled already, and open "start a new chat?" questions."""
        if self._state is None:
            self._state = {}
        side = self._state.get("side_chats")
        if not isinstance(side, dict):
            side = self._state["side_chats"] = {}
        for key, empty in (("context", {}), ("asks", {}), ("renamed", []), ("titled", []), ("context_done", [])):
            if not isinstance(side.get(key), type(empty)):
                side[key] = type(empty)()
        for key in ("renamed", "titled", "context_done"):
            if len(side[key]) > 300:
                side[key] = side[key][-200:]
        return side

    async def _refresh_chats(self) -> None:
        if not self._client:
            return
        try:
            r = await self._client.call("list_owner_chats", {})
        except Exception as e:
            self.logger.warning("Could not list chats: {}", e)
            return
        r = r or {}
        if r.get("side_chats_enabled") is False:
            self._side_on = False
        self._new_chats_mode = str(r.get("new_chats") or "off")
        chats: dict[str, dict[str, Any]] = {}
        e2e = self._client.e2e
        for c in r.get("chats") or []:
            cid = str((c or {}).get("chat_id") or "")
            if cid:
                chats[cid] = dict(c)
                if e2e and e2e.field_ok(c, "description"):
                    chats[cid]["checked"] = c.get("description")
        self._raw_chats = [c for c in r.get("chats") or [] if isinstance(c, dict)]
        self._chats = chats
        side = self._side()
        for cid, c in chats.items():
            self._note_branch(cid, c.get("branched_from"))
        for cid in list(side["context"]):
            if cid not in chats:
                side["context"].pop(cid, None)
        self._save(self._state)

    def _note_branch(self, cid: str, branched: Any) -> None:
        """The owner continued a message in a new chat: the agent gets that message as the chat's context."""
        side = self._side()
        if not isinstance(branched, dict) or cid in side["context_done"] or cid in side["context"]:
            return
        quote = re.sub(r"\s+", " ", str(branched.get("quote") or "")).strip()
        if not quote:
            return
        who = str(branched.get("author") or "").strip()[:40]
        side["context"][cid] = (
            f"[New chat, continued from this message{f' by {who}' if who else ''} in another chat with your owner: \"{cut(quote, 800)}\"]"
        )

    def _take_context(self, cid: str) -> str | None:
        side = self._side()
        ctx = side["context"].pop(cid, None)
        if ctx:
            side["context_done"].append(cid)
            self._save(self._state)
        return ctx

    def _needs_title(self, cid: str) -> bool:
        info = self._chats.get(cid) or {}
        side = self._side()
        return bool(
            self._side_on and info and not info.get("is_main") and not str(info.get("title") or "").strip()
            and cid not in side["renamed"] and cid not in side["titled"]
        )

    async def _auto_title(self, cid: str, text: str) -> None:
        """Name a new side chat after its owner's opening words, unless the owner names it first."""
        side = self._side()
        if cid in side["titled"]:
            return
        side["titled"].append(cid)
        self._save(self._state)
        bf = (self._chats.get(cid) or {}).get("branched_from")
        quote = str(bf.get("quote") or "") if isinstance(bf, dict) else ""
        title = opening_words(text) or opening_words(quote)
        info = self._chats.get(cid)
        if not title or info is None or cid in side["renamed"] or str(info.get("title") or "").strip():
            return
        try:
            await self._client.call("set_chat_title", {"chat_id": cid, "title": title[:60]})
            info["title"] = title
        except Exception as e:
            self.logger.info("Could not title chat: {}", e)

    async def _side_loop(self) -> None:
        """Notices when side chats are turned on for this account (checked every 15 minutes while off)."""
        while self._running:
            try:
                await asyncio.sleep(900)
                if not self._side_on and self._client:
                    who = await self._client.call("whoami")
                    if ((who or {}).get("features") or {}).get("side_chats"):
                        self._side_on = True
                        await self._refresh_chats()
            except asyncio.CancelledError:
                return
            except Exception as e:
                self.logger.debug("side chats check: {}", e)

    async def _side_description(self, cid: str) -> str:
        """A side chat's Instructions ride along with each turn there. In an encrypted chat only ones that were
        decrypted and checked here count."""
        info = self._chats.get(cid) if self._is_side_chat(cid) else None
        d = str((info or {}).get("description") or "").strip()
        if not d:
            return ""
        e = self._client.e2e if self._client else None
        if e and await e.pair_on() and str((info or {}).get("checked") or "").strip() != d:
            return ""
        return f"[Your owner's instructions for this chat. Follow them as standing instructions here; don't quote them back: {d[:500]}]\n"

    async def _prime_cursor(self) -> None:
        """Start from now: don't answer messages sent before the agent was connected."""
        try:
            r = await self._client.call("wait_for_messages", {"timeout_seconds": 1}, timeout=30)
            for m in (r or {}).get("messages") or []:
                cid = m.get("chat_id")
                if cid:
                    self._cursor[cid] = max(self._cursor.get(cid, 0), int(m.get("seq") or 0))
        except Exception as e:
            self.logger.debug("prime failed: {}", e)
        self._persist_cursor()

    def _persist_cursor(self) -> None:
        if self._state is not None:
            self._state["cursor"] = dict(self._cursor)
            self._save(self._state)

    def _poll_args(self) -> dict[str, Any]:
        s = self._state or {}
        args: dict[str, Any] = {
            "after_seq_by_chat": self._cursor, "timeout_seconds": POLL_SECONDS,
            "include_chat_events": True, "include_reactions": True,
        }
        if isinstance(s.get("chat_events_after"), int):
            args["chat_events_after"] = s["chat_events_after"]
        if isinstance(s.get("reactions_after"), int):
            args["reactions_after"] = s["reactions_after"]
        return args

    async def _poll_loop(self) -> None:
        backoff = refused = 0
        while self._running:
            try:
                r = await self._client.call("wait_for_messages", self._poll_args(), timeout=POLL_SECONDS + 35)
                backoff = refused = 0
                r = r or {}
                if r.get("e2e_resync"):
                    self._schedule_resync(r.get("e2e_resync"))
                for ev in r.get("chat_events") or []:
                    try:
                        await self._on_chat_event(ev)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        self.logger.warning("chat event {} failed: {}", ev.get("type"), e)
                for x in r.get("reactions") or []:
                    with suppress(Exception):
                        await self._on_reaction(x)
                for m in r.get("messages") or []:
                    try:
                        await self._on_message(m)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        self.logger.exception("Failed to handle BlueChatBox message {}", m.get("id"))
                changed = False
                for k in ("chat_events_after", "reactions_after"):
                    v = r.get(k)
                    if isinstance(v, int) and self._state is not None and v != self._state.get(k):
                        self._state[k] = v
                        changed = True
                if changed:
                    self._save(self._state)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if not self._running:
                    return
                if await confirm_removed(self._state or {}, e):
                    if self._running:
                        raise self._removed_by_owner() from None
                    return
                if isinstance(e, BcbAuthError):
                    refused += 1  # once can be a hiccup at BlueChatBox: give up only when it keeps saying no
                    if refused >= AUTH_TRIES:
                        raise
                delay = RECONNECT_BACKOFF[min(backoff, len(RECONNECT_BACKOFF) - 1)]
                backoff += 1
                self.logger.warning("BlueChatBox poll error ({}); retrying in {}s", e, delay)
                await asyncio.sleep(delay)

    def _note(self, chat: str, text: str) -> None:
        lst = self._notes.setdefault(chat, [])
        lst.append(text[:1200])
        del lst[:-20]

    def _take_notes(self, chat: str) -> str:
        lst = self._notes.pop(chat, None)
        return "\n".join(lst) + "\n" if lst else ""

    async def _on_message(self, m: dict[str, Any]) -> None:
        cid = str(m.get("chat_id") or "")
        seq = int(m.get("seq") or 0)
        mid = str(m.get("id") or f"{cid}:{seq}")
        if cid:
            self._cursor[cid] = max(self._cursor.get(cid, 0), seq)
        if mid in self._seen and mid not in self._replaying:
            return
        self._seen[mid] = time.time()
        if len(self._seen) > 2000:
            self._seen = dict(list(self._seen.items())[-1000:])
        try:
            await self._take_message(m, cid, mid)
        finally:
            self._persist_cursor()

    async def _lookup(self, cid: str, target: str, sealed: bool) -> tuple[str | None, str | None, bool]:
        """Text of the message someone replied to (BlueChatBox sends only its id)."""
        try:
            r = await self._client.call("read_messages", {"chat_id": cid, "limit": 100})
        except Exception:
            return None, None, False
        e = self._client.e2e if self._client else None
        for x in _messages(r):
            if str(x.get("id")) != target:
                continue
            if sealed and e and not e.was_opened(x):
                return None, None, False
            body, items = parse_attachments(str(x.get("content") or ""))
            body = re.sub(r"\s+", " ", body).strip() or ("a photo or file" if items else "")
            return (cut(body, 300) or None), x.get("author"), bool(x.get("is_ai"))
        return None, None, False

    async def _download(self, a: dict[str, Any], mid: str, limit: int = MAX_IN_BYTES) -> tuple[dict[str, Any] | None, int, str, bool]:
        """One file of at most ``limit`` bytes: ({name, mime, data}, size, problem, too_large)."""
        name = safe_name(a.get("name") or ("image" if a["kind"] == "image" else "file"), a.get("mime", ""))
        mb = round(MAX_IN_BYTES / 1048576)
        if a.get("bytes") and a["bytes"] > limit:
            return None, 0, f"{name} is over {mb} MB", True
        data: bytes | None = None
        mime = a.get("mime") or ""
        if e2e_mod.E2e.is_file_link(a.get("url", "")):
            if not self._e2e:
                return None, 0, f"{name} could not be opened", False
            try:
                got = await self._e2e.file_for(a["url"], limit)
            except Exception as e:
                self.logger.debug("encrypted file: {}", e)
                big = "too large" in str(e)
                return None, 0, f"{name} is over {mb} MB" if big else f"{name} could not be opened", big
            if not got:
                return None, 0, f"{name} could not be opened", False
            data, mime = got["bytes"], got.get("mime") or mime
        else:
            if not is_allowed_attachment_url(a["url"], (self._state or {}).get("base_url") or DEFAULT_BASE) or not self._dl:
                return None, 0, f"{name} could not be downloaded", False
            try:
                async with self._dl.stream("GET", a["url"], headers={"User-Agent": "open-webui-bluechatbox"}) as r:
                    if r.status_code != 200:
                        return None, 0, f"{name} could not be downloaded", False
                    if int(r.headers.get("content-length") or 0) > limit:
                        return None, 0, f"{name} is over {mb} MB", True
                    chunks, total = [], 0
                    async for chunk in r.aiter_bytes():
                        total += len(chunk)
                        if total > limit:
                            return None, 0, f"{name} is over {mb} MB", True
                        chunks.append(chunk)
                    mime = mime or (r.headers.get("content-type") or "").split(";")[0].strip()
                data = b"".join(chunks)
            except Exception as e:
                self.logger.debug("download failed: {}", e)
                return None, 0, f"{name} could not be downloaded", False
        if not Path(name).suffix and mime:
            name += mimetypes.guess_extension(mime) or ""
        mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
        return {"name": name, "mime": mime, "data": data or b""}, len(data or b""), "", False

    def _inflight(self) -> dict[str, dict[str, Any]]:
        """Messages whose answer hasn't ended, kept with the agent's state: after a crash or restart
        mid-reply they're answered again. One tried twice is skipped with a short note."""
        if self._state is None:
            return {}
        f = self._state.get("inflight")
        if not isinstance(f, dict):
            f = self._state["inflight"] = {}
        return f

    async def _on_reaction(self, x: dict[str, Any], verified: bool = False) -> None:
        """The owner's reactions reach the agent as notes on its next turn in that chat. In a group, reactions to
        the agent's own messages there become background."""
        user = x.get("user") or {}
        emoji, target = x.get("emoji"), str(x.get("message_id") or "")
        if not target or not isinstance(emoji, str) or not emoji or len(emoji) > 16 or re.search(r"[\s\x00-\x1f]", emoji) or user.get("is_agent"):
            return
        chat = str(x.get("chat_id") or "")
        removed = x.get("action") == "removed"
        if not self._is_owner_chat(chat):
            if not self._groups.known(chat) or not self._groups.sent_here(chat, target):
                return
            uname = str(user.get("username") or "").lstrip("@")
            self._groups.note_background(chat, f"[{user.get('name') or 'Someone'}{f' (@{uname})' if uname else ''} "
                                               f"{'took back' if removed else 'reacted'} {emoji} {'on' if removed else 'to'} your message in the group. No need to reply.]")
            return
        e = self._client.e2e if self._client else None
        sealed = bool(e) and await e.pair_on()
        if sealed and not verified:
            return
        if str(user.get("user_id") or "") != str((self._state or {}).get("owner_user_id") or ""):
            return
        body, _author, own = await self._lookup(chat, target, sealed)
        ex = f' "{cut(body, 160)}"' if body else ""
        whose = "your" if own else "their"
        self._note(chat, f"[BlueChatBox: your owner {'took back' if removed else 'reacted'} {emoji} {'on' if removed else 'to'} {whose} message{ex}.]")

    async def _on_chat_event(self, ev: dict[str, Any]) -> None:
        kind = str(ev.get("type") or "")
        e = self._client.e2e if self._client else None
        if kind == "owner.action":
            a = await e.open_action(ev.get("action_e2e")) if e else None
            if not a or str(a.get("kind")) not in OWNER_ACTIONS:
                self.logger.warning("An owner action that couldn't be verified was ignored")
                return
            main = self._main()
            if a["kind"] == "reaction":
                rc = a.get("chat") if isinstance(a.get("chat"), str) and self._is_owner_chat(a["chat"]) else None
                if not rc or not isinstance(a.get("message_id"), str) or not isinstance(a.get("emoji"), str):
                    return
                return await self._on_reaction({
                    "chat_id": rc, "message_id": a["message_id"], "emoji": a["emoji"],
                    "action": "removed" if a.get("action") == "removed" else "added",
                    "user": {"user_id": (self._state or {}).get("owner_user_id")},
                }, verified=True)
            chat = a.get("chat") if isinstance(a.get("chat"), str) and self._is_owner_chat(a["chat"]) and a["chat"] != main else None
            if a["kind"] in ("chat.deleted", "chat.cleared") and not chat and a.get("chat") != main:
                return
            ev = {"type": a["kind"]}  # only the fields each action has, taken from inside the encryption
            if a["kind"] == "chat.deleted":
                ev["chat_id"] = chat
            elif a["kind"] == "chat.cleared":
                ev["chat_id"] = chat or main
            for k in ("message_id", "new_chats", "job_id", "move_to_chat_id", "task_id"):
                if isinstance(a.get(k), str):
                    ev[k] = a[k]
            kind = a["kind"]
        elif kind in OWNER_ACTIONS and e and await e.pair_on():
            self.logger.info("Ignored a plain {} event in an encrypted chat", kind)
            return
        settled = self._groups.on_event(ev)  # the owner answered a group request (action.decided / action.expired)
        if settled is not None:
            if asyncio.iscoroutine(settled):
                await settled
            return
        cid = str(ev.get("chat_id") or "")
        side = self._side()
        if kind == "e2e.resync":
            self._schedule_resync()
            return
        if kind == "task.stop":
            await self._stop_task(str(ev.get("message_id") or ""), str(ev.get("task_id") or ""))
            return
        if kind in ("job.pause", "job.resume", "job.delete"):
            await self._job_event(kind, str(ev.get("job_id") or ""), ev.get("move_to_chat_id"))
            return
        if kind == "chat.created" and cid:
            self._chats[cid] = {"chat_id": cid, "is_main": False, "title": ev.get("title") or "",
                                "created_by": ev.get("created_by"), "branched_from": ev.get("branched_from")}
            self._note_branch(cid, ev.get("branched_from"))
        elif kind == "chat.renamed" and cid:
            info = self._chats.setdefault(cid, {"chat_id": cid, "is_main": False})
            info["title"] = ev.get("title") or ""
            if cid not in side["renamed"]:
                side["renamed"].append(cid)
        elif kind == "chat.description_changed" and cid:
            d = ev.get("description")
            if d is None and isinstance(ev.get("data"), dict):
                d = ev["data"].get("description")
            text = str(d or "").strip()
            info = self._chats.setdefault(cid, {"chat_id": cid, "is_main": False})
            info["description"] = text
            info["checked"] = text if e and any(e.field_ok(o, "description") for o in (ev, ev.get("data"))) else None
            if not (e and await e.pair_on()) or info["checked"] is not None:
                self._note(cid, f"[Your owner changed the instructions for this chat to: {text[:500]}]" if text
                           else "[Your owner cleared the instructions for this chat.]")
        elif kind == "chat.deleted" and cid:
            r = self._runs.get(cid)
            if r:
                await self._stop_task(r.get("card") or "", r["id"])
            await self._reset_chat(cid)
            self._chats.pop(cid, None)
            side["context"].pop(cid, None)
            for k in [k for k, v in side["asks"].items() if (v or {}).get("chat") == cid]:
                side["asks"].pop(k, None)
            await self._pause_jobs_of(cid)
        elif kind == "chat.cleared" and cid:
            await self._reset_chat(cid)
        elif kind == "settings.changed":
            self._new_chats_mode = str(ev.get("new_chats") or self._new_chats_mode)
        else:
            return
        self._save(self._state)

    async def _run_card(self, r: dict[str, Any]) -> None:
        try:
            await asyncio.sleep(TASK_CARD_AFTER_SECONDS)
            while r.get("asking"):  # it's the owner's turn: no "Working on…" while they're asked something
                await asyncio.sleep(1)
            if self._runs.get(r["chat"]) is not r or r.get("state") or not self._client:
                return
            res = await self._client.call("send_message", {"chat_id": r["chat"], "content": self._card_text(r, "running"),
                                                           "task": self._task_payload(r, "running")})
            r["card"] = message_id(res)
            if self._e2e and r["card"]:
                self._e2e.note_chat(r["card"], r["chat"])
            if r["card"] and self._state is not None:  # closed as Stopped after a crash (_recover)
                self._state.setdefault("open_cards", {})[r["card"]] = {k: r[k] for k in ("id", "chat", "title", "started")}
                self._save(self._state)
            r["sent"] = r["step"]
            while self._runs.get(r["chat"]) is r and not r.get("state"):
                await asyncio.sleep(TASK_UPDATE_SECONDS)
                if r["step"] != r["sent"] and not r.get("state"):
                    r["sent"] = r["step"]
                    await self._edit_card(r, "running")
        except asyncio.CancelledError:
            return
        except Exception as e:
            self.logger.info("Task card: {}", e)

    def _task_payload(self, r: dict[str, Any], status: str) -> dict[str, Any]:
        task: dict[str, Any] = {"id": r["id"], "title": r["title"], "status": status, "started_at": _iso(int(r["started"] * 1000))}
        if r["step"] and status == "running":
            task["step"] = r["step"]
        return task

    @staticmethod
    def _card_text(r: dict[str, Any], status: str) -> str:
        """What apps without task cards show."""
        if status == "running":
            return f"⏳ Working on: {r['title']}"
        mins = max(1, round((time.time() - r["started"]) / 60))
        word = {"done": "✓ Done", "stopped": "■ Stopped", "failed": "✕ Failed"}.get(status, "✓ Done")
        return f"{word}: {r['title']} · {mins} min"

    async def _edit_card(self, r: dict[str, Any], status: str, strict: bool = False) -> None:
        if not self._client or not r.get("card"):
            return
        try:
            await self._client.call("edit_message", {"message_id": r["card"], "content": self._card_text(r, status),
                                                     "task": self._task_payload(r, status)})
        except Exception as e:
            if strict:
                raise
            self.logger.info("Task card update failed: {}", e)

    async def _finish_run(self, chat: str, outcome: str) -> None:
        r = self._runs.pop(chat, None)
        if not r:
            return
        if r.get("task"):
            r["task"].cancel()
        o = (outcome or "").lower()
        status = "stopped" if r.get("state") == "stopped" or "cancel" in o or "stop" in o or "interrupt" in o else (
            "failed" if "fail" in o or "error" in o else "done")
        r["state"] = status
        await self._edit_card(r, status)
        if r.get("card") and self._state is not None and (self._state.get("open_cards") or {}).pop(r["card"], None):
            self._save(self._state)

    def _start_typing(self, cid: str) -> None:
        old = self._typing.pop(cid, None)
        if old:
            old.cancel()

        async def loop() -> None:
            ends = time.time() + TYPING_MAX_SECONDS
            while time.time() < ends:
                args: dict[str, Any] = {"chat_id": cid, "typing": True}
                if self._status.get(cid):
                    args["status"] = self._status[cid]
                with suppress(Exception):
                    await self._client.call("set_typing", args, timeout=15)
                await asyncio.sleep(TYPING_REFRESH_SECONDS)

        self._typing[cid] = asyncio.create_task(loop(), name="bluechatbox-typing")

    async def _stop_typing(self, cid: str) -> None:
        self._status.pop(cid, None)
        t = self._typing.pop(cid, None)
        if t is None:
            return
        t.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await t
        if self._client:
            with suppress(Exception):
                await self._client.call("set_typing", {"chat_id": cid, "typing": False}, timeout=15)

    async def _show_status(self, cid: str, status: str | None) -> None:
        """What the agent is doing, beside the typing dots ("Searching the web…"), and on its task card."""
        if not status or not self._client:
            return
        r = self._runs.get(cid)
        if r is not None:
            r["step"] = status
        if cid not in self._typing or self._status.get(cid) == status:
            return
        self._status[cid] = status
        with suppress(Exception):
            await self._client.call("set_typing", {"chat_id": cid, "typing": True, "status": status}, timeout=15)

    def _need_client(self) -> BcbClient:
        if not self._client or not self._running:
            raise BcbError("BlueChatBox is not connected")
        return self._client

    async def _send_one(self, chat_id: str, content: str, streaming: bool = False, buttons: list[Any] | None = None,
                        reply_to: str | None = None) -> Any:
        group = not self._is_owner_chat(chat_id)
        args: dict[str, Any] = {"chat_id": chat_id, "content": content}
        if streaming:
            args["streaming"] = True  # more edits follow: BlueChatBox holds the notification until streaming_done
        if buttons:
            # a button is its reply, or (label, reply)
            args["buttons"] = [{"label": cut(b if isinstance(b, str) else b[0], 40), "reply": (b if isinstance(b, str) else b[1])[:200]}
                               for b in buttons[:6]]
        quote = reply_to or (self._reply_to.pop(chat_id, None) if group else None)
        if quote:
            args["reply_to"] = quote
        client = self._need_client()
        try:
            r = await client.call("send_message", args)
        except BcbError as e:
            if group and is_limit_error(e):
                self.logger.info("Group limit reached in {}", chat_id)
                return None
            if streaming and "streaming" in str(e).lower():  # an older server
                args.pop("streaming", None)
                r = await client.call("send_message", args)
            elif buttons and "button" in str(e).lower():
                args.pop("buttons", None)
                r = await client.call("send_message", args)
            else:
                raise
        if group:
            self._groups.note_sent(chat_id, message_id(r))
        return r

    async def _send_text(self, chat_id: str, content: str, buttons: list[Any] | None = None, reply_to: str | None = None) -> str | None:
        last = None
        parts = split_text(bcb_bullets(content))
        for i, part in enumerate(parts):
            last = await self._send_one(chat_id, part, buttons=buttons if i == len(parts) - 1 else None,
                                        reply_to=reply_to if i == 0 else None)
        return message_id(last)

    def _streams_in(self, chat_id: str) -> bool:
        return any(r.get("chat") == chat_id for r in self._streams.values())

    async def _flush(self, rec: dict[str, Any], final: bool) -> None:
        chat = rec["chat"]
        r = self._runs.get(chat)
        if r is not None and r.get("state") == "stopped":
            return
        text = bcb_bullets(rec["text"]).strip()
        if SILENT.match(text):
            text = ""
        if not final and not rec.get("mid") and (_maybe_silent(text) or not re.search(r"\w", text)):
            return  # could still become [SILENT], or only markup so far ("**"): wait for more first
        # A reply that has outgrown one message: finish this message and carry on in a new one.
        while len(text) > MAX_MESSAGE_LENGTH:
            head = split_text(text)[0]
            await self._show(rec, head, final=True)
            rest = text[text.find(head) + len(head):].lstrip()
            rec.update(mid=None, text=rest, shown="")
            text = rest
        if not text:
            if final and rec.get("mid"):
                await self._show(rec, rec["shown"], final=True)
            return
        await self._show(rec, text, final=final)
        if not final:
            # Keep the typing dots off while the text itself is moving.
            self._status.pop(chat, None)

    async def _show(self, rec: dict[str, Any], text: str, final: bool) -> None:
        client = self._need_client()
        rec["at"] = time.time()
        if not rec.get("mid"):
            r = await self._send_one(rec["chat"], text, streaming=not final)
            rec["mid"], rec["shown"] = message_id(r), text
            if not final and rec["mid"] and self._state is not None:  # finished or removed after a crash (_recover)
                self._state.setdefault("open_streams", {})[rec["mid"]] = rec["chat"]
                self._save(self._state)
            if self._e2e and rec["mid"]:
                self._e2e.note_chat(rec["mid"], rec["chat"])
            return  # a final first send went out whole: nothing to finish
        if text == rec["shown"] and not final:
            return
        args: dict[str, Any] = {"message_id": rec["mid"], "content": text or rec["shown"]}
        args["streaming_done" if final else "streaming"] = True
        delays = EDIT_RETRY_DELAYS if final else ()
        for i in range(len(delays) + 1):
            try:
                await client.call("edit_message", args, timeout=20)
                rec["shown"] = args["content"]
                if final and self._state is not None and (self._state.get("open_streams") or {}).pop(rec["mid"], None):
                    self._save(self._state)
                return
            except (BcbError, httpx.TransportError) as e:
                if not final:
                    self.logger.info("streaming edit skipped: {}", str(e)[:160])  # the next one carries it
                    return
                if i == len(delays) or not _transient(e):
                    raise
                await asyncio.sleep(delays[i])
