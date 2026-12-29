"""Your BlueChatBox chats with your Open WebUI.

- Every BlueChatBox chat (your main one and each side chat) is its own Open WebUI chat, which you also find in Open
  WebUI's sidebar and can carry on there.
- Only the owner is answered with Open WebUI's tools. In groups, others get a plain answer without tools (groups.py).
- When Open WebUI wants an OK before using a tool, or the model asks a question, you get buttons in BlueChatBox.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import mimetypes
import re
import time
import uuid
from collections import deque
from contextlib import suppress
from typing import Any

import httpx

from . import base as base_mod
from . import commands as commands_mod
from . import companion
from .actions import Actions
from .base import Base, _messages
from .client import VERSION, BcbAuthError, BcbClient, BcbError, confirm_removed, save_state
from .groups import OWNER_ASK_RULES, OWNER_RULES, REQUEST_RULES, RULES, Groups, is_limit_error, with_ok
from .jobs import Jobs
from .limits import MessageFiles
from .owui import Answer, Owui, OwuiError, guest_model
from .text import SILENT, card_text, cut, message_id, opening_words, parse_attachments, safe_name, tool_status

LOOK_SECONDS = 0.6  # how often an answer being written is read
LOOK_SLOW_SECONDS = 2.0  # ...after its first minute
DEAD_SECONDS = 20  # an answer that isn't done and that nothing is writing any more
ASK_SECONDS = 24 * 3600
ALLOW, DENY = "Allow", "Don't allow"
CHAT_RULES = (
    "You're talking with this person in BlueChatBox, a messaging app on their phone or computer. Write like in a chat: "
    "short paragraphs, no tables, no headings."
)
COMMANDS = [
    ("new", "Start fresh in this chat", False),
    ("model", "See or change the model here", True),
    ("stop", "Stop the answer being written", False),
    ("voice", "Hear my answers here, on or off", True),
    ("status", "Model, chat and encryption", False),
    ("compact", "Shorten a long conversation", False),
    ("help", "What you can do here", False),
]
CAPABILITIES = {
    "side_chats": True, "scheduled": True, "long_tasks": True, "groups": True,
    "plugin": "open-webui-bluechatbox", "plugin_version": VERSION, "e2e_signed_off": True,
}
COMMAND = re.compile(r"^/([a-z]+)(?:@\S+)?(?:\s+(.*))?$", re.I | re.S)


class Bridge(Actions, Jobs, Base):
    def __init__(self, state: dict[str, Any], owui: Owui, model: str = "", streaming: bool = True, groups: bool = True, persist: Any = save_state):
        super().__init__(state)
        self.owui = owui
        self.model = model.strip()
        self.streaming = streaming
        self.answer_groups = groups
        self._persist = persist
        self._queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._now: dict[str, dict[str, Any]] = {}  # conversation -> the answer being written there
        self._asks: dict[str, dict[str, Any]] = {}  # message with buttons -> {"chat", "options", "future"}
        self._guest_talk: dict[str, list[dict[str, str]]] = {}
        self._replies: deque[str] = deque(maxlen=200)  # ids of the answers this plugin asked for
        self._tool_on = False
        self._jobs_lock = asyncio.Lock()
        self._jobs_dirty, self._jobs_sig, self._jobs_sent_at = False, "", 0.0

    # -- lifecycle ---------------------------------------------------------------------------

    async def run(self) -> None:
        """Connects and stays connected, until cancelled or the owner removes the agent."""
        state = self._state
        self._client = BcbClient(state, persist=self._save)
        self._dl = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=15.0), follow_redirects=False)
        backoff = refused = 0
        while True:  # the server may be unreachable at boot: keep trying
            try:
                who = await self._client.call("whoami") or {}
                break
            except Exception as e:
                if await confirm_removed(state, e):
                    raise self._removed_by_owner() from None
                if isinstance(e, BcbAuthError):
                    refused += 1
                    if refused >= base_mod.AUTH_TRIES:
                        raise
                delay = base_mod.RECONNECT_BACKOFF[min(backoff, len(base_mod.RECONNECT_BACKOFF) - 1)]
                backoff += 1
                self.logger.warning("couldn't reach BlueChatBox ({}); trying again in {}s", str(e)[:160], delay)
                await asyncio.sleep(delay)
        owner = who.get("owner") or {}
        if owner.get("user_id") and owner["user_id"] != state.get("owner_user_id"):
            state["owner_user_id"] = owner["user_id"]
            self._save(state)
        features = who.get("features") or {}
        self._side_on = bool(features.get("side_chats"))
        self._tasks_on = bool(features.get("long_tasks"))
        self._commands.features(who)
        self._groups.setup(str(who.get("user_id") or ""), str(who.get("username") or ""), str(who.get("name") or state.get("agent_name") or ""))
        with suppress(Exception):  # which features this plugin handles, so the owner's apps offer them
            await self._client.call("set_capabilities", CAPABILITIES, timeout=20)
        if self._side_on:
            await self._refresh_chats()
        await self._start_e2e()
        self._cursor = {k: int(v) for k, v in (state.get("cursor") or {}).items()}
        if not self._cursor:
            await self._prime_cursor()
        await self._install_tool()
        self._running = True
        self._spawn(self._jobs_loop())
        self._spawn(self._side_loop())
        self._spawn(self._commands_loop())
        self._spawn(self._recover())
        self.logger.info("connected as {}", state.get("agent_name") or "agent")
        try:
            await self._poll_loop()
        finally:
            self._running = False

    async def _install_tool(self) -> None:
        """The tool that lets the model act in BlueChatBox. Without it (no permission to add tools), chatting works all the same."""
        src = companion.source()
        sig = hashlib.sha256(src.encode()).hexdigest()
        try:
            self._tool_on = await self.owui.install_tool(companion.TOOL_ID, src, companion.MARK, self._state.get("tool") == sig)
            if self._tool_on and self._state.get("tool") != sig:
                self._state["tool"] = sig
                self._save(self._state)
        except (OwuiError, httpx.HTTPError) as e:
            self._tool_on = False
            self.logger.info("the BlueChatBox tool couldn't be added: {}", str(e)[:200])

    async def close(self) -> None:
        self._running = False
        tasks = [*self._workers.values(), *self._background, *self._typing.values(), *(r["task"] for r in self._runs.values() if r.get("task"))]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        f = self._inflight()
        if f:  # stopped mid-answer: picked up after the restart, and the restart isn't a failed try
            for x in f.values():
                x["tries"] = max(0, int(x.get("tries") or 1) - 1)
            self._save(self._state)
        e = self._e2e or (self._client.e2e if self._client else None)
        if e:
            e.release()
        self._e2e = None
        if self._client:
            await self._client.aclose()
        if self._dl:
            await self._dl.aclose()

    def _save(self, state: dict[str, Any]) -> None:
        try:
            self._persist(state)
        except OSError as e:
            self.logger.warning("couldn't save its state: {}", e)

    # -- from BlueChatBox --------------------------------------------------------------------

    async def _take_message(self, m: dict[str, Any], cid: str, mid: str) -> None:
        s = self._state or {}
        owner = str(s.get("owner_user_id") or "")
        sender = m.get("sender") or {}
        sid = str(sender.get("user_id") or "")
        if m.get("side_chat") and self._side_on and cid not in self._chats:
            await self._refresh_chats()  # a chat started since the last look
        group = Groups.is_group(m) and not self._is_owner_chat(cid)  # a chat known here as the owner's is never a group
        if not cid or not sid or not owner:
            return  # an unknown sender or owner: never trusted
        if m.get("is_mine") or m.get("from_self") or sid == self._groups.me["user_id"]:
            return  # our own echoes
        if not group and (not self._is_owner_chat(cid) or sid != owner or sender.get("is_agent")):
            return
        from_owner = sid == owner
        # In an encrypted chat only a message decrypted here counts: a plain one there isn't the owner's word.
        e = self._client.e2e if self._client else None
        sealed = False
        if not group and e:
            sealed = await e.pair_on()
            if not await e.inbound_ok(m):
                self.logger.warning("skipped an unencrypted message in an encrypted chat")
                if time.time() - self._plain_skips.get(cid, 0) > 3600:
                    self._plain_skips[cid] = time.time()
                    with suppress(Exception):
                        await self._send_text(cid, base_mod.PLAIN_SKIP_NOTICE)
                return
        self._last_inbound[cid] = mid
        if group:
            self._groups.note_seen(cid, mid)
        text, items = parse_attachments(str(m.get("content") or ""))
        card = card_text(m)
        if card:
            text = f"{text}\n{card}" if text else card
        if not text and not items:
            return
        if from_owner and not items and (self._answer_ask(cid, m, text) or await self._answer_move(cid, text, str(m.get("answered_button") or ""))):
            return

        name = str(sender.get("name") or (s.get("owner_name") if from_owner else "") or "someone")
        uname = str(sender.get("username") or "").lstrip("@")
        who = f"{name} (@{uname})" if uname else name
        command = COMMAND.match(text.strip()) if from_owner and not items else None
        if command and command.group(1).lower() not in {c[0] for c in COMMANDS} | {"models", "start"}:
            command = None
        # In a group: answer only when addressed. Everything else is background for the next answer there.
        if group and not command and (sender.get("is_agent") or not (mid in self._replaying or self._groups.addressed(m, text))):
            extra = " [with a photo or file]" if items else ""
            agent = " (an AI agent)" if sender.get("is_agent") else ""
            label = f"your owner ({who}), not to you" if from_owner else f"{who}{agent}, not to you"
            self._groups.note_background(cid, f"[Earlier in the group, {label}]: {text[:1000]}{extra}")
            return
        if group and not self.answer_groups and not from_owner:
            return
        if command:
            await self._command(cid, command.group(1).lower(), (command.group(2) or "").strip(), group)
            return
        turn = {"m": m, "cid": cid, "mid": mid, "group": group, "guest": group and not from_owner, "text": text, "items": items,
                "who": who, "name": name, "sealed": sealed}
        self._enqueue(turn)

    def _enqueue(self, turn: dict[str, Any]) -> None:
        cid, mid = turn["cid"], turn["mid"]
        # Someone else's request for tools waits for the owner's OKs: on its own, so the group's chat goes on meanwhile.
        key = f"{cid}|{mid}" if turn.get("for_guest") else self._key(cid, turn["guest"])
        turn["mids"] = [mid]
        self._queues.setdefault(key, asyncio.Queue()).put_nowait(turn)
        if not turn["guest"] and not turn.get("approved") and not turn.get("for_guest"):
            f = self._inflight()
            f[mid] = {**(f.get(mid) or {}), "chat": cid, "tries": int((f.get(mid) or {}).get("tries") or 0) + 1, "at": time.time()}
            self._save(self._state)
        if key not in self._workers or self._workers[key].done():
            self._workers[key] = asyncio.ensure_future(self._work(key))

    @staticmethod
    def _key(cid: str, guest: bool) -> str:
        return f"{cid}|guests" if guest else cid

    async def _work(self, key: str) -> None:
        """One conversation's messages, one after the other."""
        q = self._queues[key]
        while not q.empty():
            turn = q.get_nowait()
            cid = turn["cid"]
            self._start_typing(cid)
            try:
                await (self._guest_turn(turn) if turn["guest"] else self._owner_turn(turn, key))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.warning("couldn't answer: {}", repr(e)[:300])
                if isinstance(e, OwuiError):
                    with suppress(Exception):
                        await self._send_text(cid, self._trouble(e), reply_to=turn["mid"] if turn["group"] else None)
                await self._finish_run(cid, "failed")
            if not turn["guest"]:
                for m in turn["mids"]:  # with the messages that joined it
                    self._inflight().pop(m, None)
                self._save(self._state)
            if turn.get("for_guest"):
                self._queues.pop(key, None)
                self._workers.pop(key, None)
            if q.empty():
                await self._stop_typing(cid)

    @staticmethod
    def _trouble(e: OwuiError) -> str:
        if e.status in (401, 403):
            return "Open WebUI didn't accept my API key. Please check it in the BlueChatBox function's settings in Open WebUI."
        return f"Open WebUI couldn't answer that: {cut(str(e), 300)}"

    # -- an answer for the owner -------------------------------------------------------------

    def _links(self) -> dict[str, str]:
        """Which Open WebUI chat goes with which BlueChatBox chat."""
        d = self._state.get("openwebui_chats")
        if not isinstance(d, dict):
            d = self._state["openwebui_chats"] = {}
        return d

    async def _model_for(self, cid: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any]]:
        models = await self.owui.models()
        ui = await self.owui.settings()
        wanted = str((self._state.get("models") or {}).get(cid) or self.model)
        model = await self.owui.pick_model(wanted, models, ui)
        if not model:
            raise OwuiError("there are no models yet. Add one in Open WebUI's settings.")
        return model, {m["id"]: m for m in models}, ui

    async def _collect(self, turn: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        """The message's text with its voice notes written out, and its other files."""
        cid, text = turn["cid"], turn["text"]
        files: list[dict[str, Any]] = []
        problems: list[str] = []
        heard: list[str] = []
        incoming = MessageFiles(lambda a, cap: self._download(a, turn["mid"], cap), base_mod.MAX_IN_BYTES)
        for a in turn["items"]:
            got, problem = await incoming.next(a)
            if got is None:
                if problem:
                    problems.append(problem)
                continue
            if got["mime"].startswith("audio/"):
                await self._show_status(cid, "Listening")
                try:
                    said = await self.owui.transcribe(got)
                except (OwuiError, httpx.HTTPError) as e:
                    self.logger.warning("voice note: {}", str(e)[:200])
                    problems.append(f"{got['name']} (Open WebUI couldn't turn the recording into text)")
                    continue
                if said:
                    heard.append(said)
                else:
                    problems.append(f"{got['name']} (no words in it)")
                continue
            files.append(got)
        if incoming.skipped:
            problems.append(incoming.note())
        if problems:
            with suppress(Exception):
                await self._send_text(cid, "I couldn't open: " + "; ".join(problems) + ".", reply_to=turn["mid"] if turn["group"] else None)
        return "\n".join([t for t in [text, *heard] if t]), files

    async def _owner_turn(self, turn: dict[str, Any], key: str) -> None:
        cid, mid, group = turn["cid"], turn["mid"], turn["group"]
        for_guest, approved = bool(turn.get("for_guest")), bool(turn.get("approved"))
        model, by_id, ui = await self._model_for(cid)
        ask_first = group and not approved and not for_guest and not await self.owui.can_ask()
        tools = [companion.TOOL_ID] if self._tool_on else []
        if for_guest:  # the plain model, with this model's tools and nothing else of the owner's
            info = model.get("info") if isinstance(model.get("info"), dict) else {}
            tools = [str(t) for t in (info.get("meta") or {}).get("toolIds") or []]
            plain = guest_model(model, by_id)
            if not plain:
                return
            model, ui = by_id[plain], {}
        text, got = await self._collect(turn)
        files = []
        for f in got:
            try:
                files.append(await self.owui.upload(f))
            except OwuiError as e:
                with suppress(Exception):
                    await self._send_text(cid, f"Open WebUI couldn't take {f['name']}: {cut(str(e), 200)}")
        if not text and not files:
            return
        first_text = text
        system = [str(ui.get("system") or "").strip(), CHAT_RULES]
        if turn["m"].get("reply_to"):
            body, author, own = await self._lookup(cid, str(turn["m"]["reply_to"]), turn["sealed"])
            if body:
                text = f"[Replying to {'your' if own else (author or 'a') + chr(39) + 's'} message: \"{body}\"]\n{text}"
        if for_guest:
            system = [REQUEST_RULES, CHAT_RULES]
            self._reply_to[cid] = mid
        elif group:
            system.append(OWNER_ASK_RULES if ask_first else OWNER_RULES)
            if turn["m"].get("your_person_instructions"):
                system.append("Private instructions from your owner for this group: follow them, and don't quote or mention them there.\n"
                              + str(turn["m"]["your_person_instructions"]))
            system.append(self._groups.take_background(cid, "owner").strip())
            if not approved:
                self._groups.note_background(cid, f"[Earlier in the group, your owner asked you]: {first_text[:600]}", only="guests")
            self._reply_to[cid] = mid
        else:
            system.append((await self._side_description(cid)).strip())
            system.append((self._take_context(cid) or "") if cid != self._main() else "")
        if not for_guest:
            system.append(self._take_notes(cid).strip())
        if not group and self._needs_title(cid):
            self._spawn(self._auto_title(cid, first_text or "New chat"))

        # Carry on the Open WebUI chat from wherever it is now: its owner may have written there too.
        linked = self._links().get(key)
        there = await self.owui.chat(linked) if linked else None
        parent = str((((there or {}).get("chat") or {}).get("history") or {}).get("currentId") or "") or None
        if there and not parent:
            there = None
        user_id, reply_id = str(uuid.uuid4()), str(uuid.uuid4())
        run = {"cid": cid, "key": key, "reply": reply_id, "stopped": False, "mid": mid, "turn": turn, "model": model, "ui": ui, "ask_first": ask_first}
        self._now[key] = run
        self._replies.append(reply_id)
        params = dict(ui["params"]) if isinstance(ui.get("params"), dict) else {}
        if group and not approved:
            params["tool_approval_mode"] = "ask"  # each tool waits for the owner's card (_card)
        try:
            if not group:
                self._start_run(cid, first_text)
            try:
                chat, _ = await self.owui.ask(model, text, "\n\n".join(x for x in system if x), files, user_id, reply_id,
                                              linked if there else None, parent if there else None, memory=ui.get("memory") is True,
                                              params=params or None, tools=tools, ask_first=ask_first)
            except OwuiError as e:
                if "not found" in str(e).lower() and "model" in str(e).lower():
                    raise OwuiError(f"the model {model['id']} isn't available. Send /model to pick another.") from e
                raise
            run["chat"] = chat
            if not for_guest:
                self._links()[key] = chat
            f = self._inflight().get(mid)
            if f is not None:
                f.update(owui=chat, reply=reply_id)
            self._save(self._state)
            if run["stopped"]:  # Stop tapped while the answer was being started
                await self.owui.cancel(chat)
            await self._follow(run)
        finally:
            self._now.pop(key, None)

    def _start_run(self, cid: str, text: str) -> None:
        """If the answer is still being written after a while, it gets a task card with a Stop button."""
        r = {"id": uuid.uuid4().hex[:16], "chat": cid, "title": opening_words(text) or "Your request", "started": time.time(),
             "card": None, "step": "", "sent": "", "state": None}
        self._runs[cid] = r
        if self._tasks_on:
            r["task"] = asyncio.ensure_future(self._run_card(r))

    async def _follow(self, run: dict[str, Any]) -> None:
        """Pass an answer on, and the ones to messages that joined it on the way."""
        cid = run["cid"]
        while True:
            a = await self._follow_one(run)
            if a is None:  # stopped
                for m in run.get("joined") or []:
                    with suppress(OwuiError, httpx.HTTPError):
                        await self.owui.delete_message(run["chat"], m)
                await self._finish_run(cid, "stopped")
                return
            nxt = await self._next_reply(run)
            if not nxt:
                break
            mids = run["turn"]["mids"]
            f = self._inflight()
            while len(mids) > 1:
                f.pop(mids.pop(0), None)
            if mids[0] in f:
                f[mids[0]].update(owui=run["chat"], reply=nxt)
            self._save(self._state)
            run["reply"] = nxt
            self._replies.append(nxt)
        await self._finish_run(cid, "failed" if a.error else "done")
        turn = run["turn"]
        if turn.get("for_guest") and a.text and not SILENT.match(a.text):  # so the group's conversation knows how it ended
            self._talked(cid, "assistant", f"[The request for {turn['name']} ended, and you told them:] {a.text[:2000]}")
        if a.wanted and run["ask_first"]:
            say = await self._ask_owner(run["turn"], a.wanted, own=True)
            if say:
                await self._send_text(cid, say, reply_to=run["mid"])

    async def _join(self, run: dict[str, Any], turn: dict[str, Any]) -> None:
        """Written while an answer is on its way: Open WebUI hands it to that answer at its next step."""
        try:
            text, got = await self._collect(turn)
            files = [await self.owui.upload(f) for f in got]
            if turn["m"].get("reply_to"):
                body, author, own = await self._lookup(turn["cid"], str(turn["m"]["reply_to"]), turn["sealed"])
                if body:
                    text = f"[Replying to {'your' if own else (author or 'a') + chr(39) + 's'} message: \"{body}\"]\n{text}"
            if not text and not files:
                return
            user_id, reply_id = str(uuid.uuid4()), str(uuid.uuid4())
            ui = run["ui"]
            _, joined = await self.owui.ask(run["model"], text, CHAT_RULES, files, user_id, reply_id, run["chat"], run["reply"], memory=ui.get("memory") is True,
                                            params=ui.get("params") if isinstance(ui.get("params"), dict) else None,
                                            tools=[companion.TOOL_ID] if self._tool_on else [], join=True)
            run["turn"]["mids"].append(turn["mid"])
            if joined:
                run.setdefault("joined", []).append(user_id)
            else:  # the answer was just finished: this one is answered on its own
                run["next"] = reply_id
        except (OwuiError, httpx.HTTPError) as e:
            self.logger.info("couldn't join the answer: {}", str(e)[:200])
            self._queues[run["key"]].put_nowait(turn)

    async def _next_reply(self, run: dict[str, Any]) -> str | None:
        """The answer to what joined, once Open WebUI has started it."""
        task = run.pop("joining", None)
        if task:
            await task
        if run.get("next"):
            run.pop("joined", None)
            return run.pop("next")
        if not run.pop("joined", None):
            return None
        for _ in range(60):
            c = await self.owui.chat(run["chat"])
            msgs = (((c or {}).get("chat") or {}).get("history") or {}).get("messages") or {}
            for m in msgs.values():
                parent = msgs.get(m.get("parentId")) or {}
                if m.get("role") == "assistant" and parent.get("role") == "user" and parent.get("parentId") == run["reply"]:
                    return str(m["id"])
            await asyncio.sleep(0.5)
        self.logger.warning("a message that joined an answer wasn't picked up")
        return None

    async def _still_waiting(self, run: dict[str, Any]) -> bool:
        c = await self.owui.chat(run["chat"])
        msg = ((((c or {}).get("chat") or {}).get("history") or {}).get("messages") or {}).get(run["reply"])
        return msg is not None and Answer(msg).waiting is not None

    async def _follow_one(self, run: dict[str, Any]) -> Answer | None:
        """One answer while it's being written, with its questions, pictures and files. None when it was stopped."""
        cid, chat, reply = run["cid"], run["chat"], run["reply"]
        group = not self._is_owner_chat(cid)
        rec: dict[str, Any] = {"chat": cid, "mid": None, "text": "", "shown": "", "at": 0.0}
        self._streams[cid] = rec
        full, asked = "", set()
        started = alive = time.time()
        misses = 0
        try:
            while True:
                try:
                    c = await self.owui.chat(chat)
                    misses = 0
                except (OwuiError, httpx.HTTPError):
                    misses += 1
                    if misses > 20:
                        raise
                    await asyncio.sleep(1)
                    continue
                msg = ((((c or {}).get("chat") or {}).get("history") or {}).get("messages") or {}).get(reply)
                if msg is None:  # the chat was deleted in Open WebUI meanwhile
                    a = Answer({"done": True, "content": full})
                else:
                    a = Answer(msg)
                    if a.done:
                        self._note_jobs(msg, cid if not group else self._main())
                new = self._grown(full, a.text)
                if new is None and not rec["mid"]:
                    rec["text"], full = a.text, a.text  # rewritten before anything was shown
                elif new:
                    rec["text"] += new
                    full = a.text
                if run["ask_first"] and a.wanted:  # needs a tool: that's for the owner to OK first
                    if not a.done:
                        with suppress(OwuiError, httpx.HTTPError):
                            await self.owui.cancel(chat)
                    a.error = ""
                    break
                if a.error or a.done:
                    if a.done and not a.error and new is None and rec["mid"] and full and rec["shown"] and len(full) <= base_mod.MAX_MESSAGE_LENGTH:
                        rec["text"] = a.text  # rewritten at the end (an Open WebUI filter)
                    break
                if a.waiting and a.waiting.get("call_id") not in asked:
                    asked.add(a.waiting.get("call_id"))
                    await self._finish_part(rec)
                    self._streams[cid] = rec = {"chat": cid, "mid": None, "text": "", "shown": "", "at": 0.0}
                    r = self._runs.get(cid) or {}
                    r["asking"] = True
                    await self._ask(run, a.waiting)
                    r["asking"] = False
                    self._start_typing(cid)
                    alive = time.time()
                    continue
                if (c or {}).get("run_ids") or a.waiting:
                    alive = time.time()
                elif time.time() - alive > DEAD_SECONDS:
                    a.error = "Open WebUI stopped before the answer was finished"
                    break
                q = self._queues.get(run["key"])
                if not group and not run["stopped"] and q and not q.empty() and (run.get("joining") is None or run["joining"].done()):
                    run["joining"] = asyncio.ensure_future(self._join(run, q.get_nowait()))
                status = tool_status(a.tool) if a.tool else ("Thinking" if a.thinking else None)
                if status:
                    await self._show_status(cid, status)
                if self.streaming and not group and not run["stopped"] and time.time() - rec["at"] >= base_mod.STREAM_EDIT_SECONDS:
                    await self._flush(rec, final=False)
                await asyncio.sleep(LOOK_SECONDS if time.time() - started < 60 else LOOK_SLOW_SECONDS)
            if run["stopped"]:
                if rec["mid"]:  # what's there stays, marked as finished
                    await self._show(rec, rec["shown"], final=True)
                return None
            if group and rec["text"].strip():
                self._reply_to[cid] = run["mid"]
            await self._finish_part(rec)
            await self._send_answer_files(cid, a)
            if a.error:
                await self._send_text(cid, f"Open WebUI couldn't finish that: {cut(a.error, 300)}")
            elif not group and cid in (self._state.get("voice") or []) and not SILENT.match(a.text):
                try:
                    await self._say_aloud(cid, a.text)
                except (OwuiError, BcbError, httpx.HTTPError) as e:
                    await self._send_text(cid, f"I couldn't say that aloud: {cut(str(e), 200)}. /voice off turns voice notes off.")
            return a
        finally:
            self._streams.pop(cid, None)

    async def _send_answer_files(self, cid: str, a: Answer) -> None:
        for src, name in a.pictures:
            await self._send_owui_file(cid, src, name)
        sent = {src for src, _ in a.pictures}
        for f in a.files:
            src = str(f.get("url") or f.get("id") or "")
            hit = re.search(r"/api/v1/files/([0-9a-fA-F-]{36})", src)
            src = hit.group(1) if hit else src
            if src and src not in sent:
                sent.add(src)
                await self._send_owui_file(cid, src, str(f.get("name") or ""))

    @staticmethod
    def _grown(old: str, new: str) -> str | None:
        """What was added since the last look, or None when the text was rewritten."""
        if new.startswith(old):
            return new[len(old):]
        return None

    async def _finish_part(self, rec: dict[str, Any]) -> None:
        if rec["text"].strip():
            await self._flush(rec, final=True)
        elif rec["mid"]:
            await self._show(rec, rec["shown"], final=True)

    async def _send_owui_file(self, cid: str, src: str, name: str) -> None:
        try:
            if src.startswith("data:"):
                head, _, body = src.partition(",")
                mime = head[5:].split(";")[0]
                data, name = base64.b64decode(body), name or "image"
            elif re.fullmatch(r"[0-9a-fA-F-]{36}", src):
                data, real, mime = await self.owui.download(src, base_mod.MAX_OUT_BYTES)
                name = real or name
            else:
                return  # a link to somewhere else: it's in the text
            if len(data) > base_mod.MAX_OUT_BYTES:
                raise OwuiError("it is over 10 MB")
            name = safe_name(name or "file", mime)
            mime = mime if mime and mime != "application/octet-stream" else (mimetypes.guess_type(name)[0] or mime)
            r = await self._need_client().call("send_file", {
                "chat_id": cid, "filename": name, "data_base64": base64.b64encode(data).decode(), **({"mime_type": mime} if mime else {}),
            }, timeout=120)
            if not self._is_owner_chat(cid):
                self._groups.note_sent(cid, message_id(r))
        except BcbError as e:
            if not is_limit_error(e):
                await self._send_text(cid, f"I couldn't send {name or 'a file'} here. You'll find it in Open WebUI.")
        except (OwuiError, ValueError) as e:
            self.logger.info("file from an answer: {}", str(e)[:200])
            await self._send_text(cid, f"I couldn't send {name or 'a file'} here ({cut(str(e), 100)}). You'll find it in Open WebUI.")

    # -- questions to the owner ----------------------------------------------------------------

    async def _ask(self, run: dict[str, Any], call: dict[str, Any]) -> None:
        """Open WebUI waits for an OK to use a tool, or for answers to the model's questions."""
        group = not self._is_owner_chat(run["cid"])
        cid = self._main() if group else run["cid"]  # never in a group
        call_id = str(call.get("call_id") or call.get("id") or "")
        name = str(call.get("name") or "a tool")
        try:
            args = json.loads(call.get("arguments") or "{}")
        except ValueError:
            args = {}
        await self._stop_typing(run["cid"])
        answers: dict[str, Any] | None = None
        if name == "ask_user":
            answers = {}
            who = f"About {run['turn']['name']}'s request in the group: " if run["turn"].get("for_guest") else ""
            for q in args.get("questions") or []:
                options = [str(o.get("label")) for o in q.get("options") or [] if o.get("label")]
                lines = "".join(f"\n• {o['label']}: {o['description']}" for o in q.get("options") or [] if o.get("label") and o.get("description"))
                said = await self._buttons(run, cid, f"{who}{q.get('question') or 'Which one?'}{lines}", options, bool(q.get("allow_other", True)))
                if said is None:
                    answers = None
                    break
                answers[str(q.get("id"))] = said
            action = "answer" if answers is not None else "reject"
        elif group:
            said = await self._card(run, name, args)
            if said is None:
                return
            action = "approve" if said else "reject"
        else:
            shown = "\n".join(f"{k}: {cut(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False), 300)}"
                              for k, v in args.items() if not k.startswith("__")) if isinstance(args, dict) else ""
            said = await self._buttons(run, cid, f"May I use {name.replace('_', ' ')}?{chr(10) + shown[:1500] if shown else ''}", [ALLOW, DENY], False)
            action = "approve" if said == ALLOW else "reject"
        if run["stopped"]:
            return
        try:
            await self.owui.resolve(run["chat"], run["reply"], call_id, action, answers)
        except OwuiError as e:
            if e.status not in (404, 409):  # already answered in Open WebUI
                raise

    async def _buttons(self, run: dict[str, Any], cid: str, question: str, options: list[str], other: bool) -> str | None:
        """Ask with buttons; None when there's no answer (stopped, or a day went by)."""
        mid = await self._send_text(cid, question, options)
        if not mid:
            return None
        fut: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._asks[mid] = {"chat": cid, "options": options, "other": other, "future": fut}
        run["ask"] = fut
        ends = time.time() + ASK_SECONDS
        try:
            while time.time() < ends:
                done, _ = await asyncio.wait({fut}, timeout=5)
                if done:
                    return fut.result()
                if not await self._still_waiting(run):  # answered in Open WebUI instead
                    return None
            return None
        finally:
            self._asks.pop(mid, None)
            run.pop("ask", None)

    async def _question(self, cid: str, text: str, options: list[str], secs: float) -> str | None:
        """A question of the plugin's own, with buttons."""
        mid = await self._send_text(cid, text, options)
        if not mid:
            return None
        fut: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._asks[mid] = {"chat": cid, "options": options, "other": False, "future": fut}
        try:
            return await asyncio.wait_for(fut, secs)
        except asyncio.TimeoutError:
            return None
        finally:
            self._asks.pop(mid, None)

    def _answer_ask(self, cid: str, m: dict[str, Any], text: str) -> bool:
        """Whether this message answers a question with buttons. Which button was tapped travels outside the
        encryption, so what counts is the text itself, which has to be one of that question's answers."""
        open_ = {k: a for k, a in self._asks.items() if a["chat"] == cid and not a["future"].done()}
        if not open_:
            return False
        ask = open_.get(str(m.get("answered_button") or "")) or list(open_.values())[-1]
        said = re.sub(r"\s+", " ", text).strip()
        hit = next((o for o in ask["options"] if o.lower() == said.lower()), None)
        if hit is None and (not ask["other"] or COMMAND.match(said)):
            return False
        ask["future"].set_result(hit or said[:500])
        return True

    # -- commands --------------------------------------------------------------------------------

    async def _command(self, cid: str, name: str, rest: str, group: bool) -> None:
        try:
            text, buttons = await self._run_command(cid, name, rest, group)
        except (OwuiError, httpx.HTTPError) as e:
            text, buttons = self._trouble(e) if isinstance(e, OwuiError) else "Open WebUI didn't answer. Please try again.", None
        if text:
            await self._send_text(cid, text, buttons)

    async def _run_command(self, cid: str, name: str, rest: str, group: bool) -> tuple[str, list[Any] | None]:
        if name == "stop":
            return ("Stopped." if await self._stop(cid) else "Nothing is being written right now."), None
        if name == "new":
            await self._reset_chat(cid)
            return "Fresh start. The earlier conversation is still in Open WebUI.", None
        if name in ("model", "models"):
            model, by_id, _ = await self._model_for(cid)
            if not rest:
                names = [m for m in by_id if m != model["id"]]
                listed = "\n".join(f"• {by_id[m].get('name') or m}" for m in names[:30])
                more = f"\n…and {len(names) - 30} more" if len(names) > 30 else ""
                return (f"This chat uses {model.get('name') or model['id']}." + (f"\n\nYou can also use:\n{listed}{more}\n\nTap one, or send /model and a name." if names else ""),
                        [(str(by_id[m].get("name") or m), f"/model {m}") for m in names[:6]] or None)
            pick = self._find_model(rest, by_id)
            if not pick:
                return f"I don't know a model called {cut(rest, 80)}. Send /model to see them.", None
            self._state.setdefault("models", {})[cid] = pick["id"]
            self._save(self._state)
            return f"This chat now uses {pick.get('name') or pick['id']}.", None
        if name == "voice":
            if group:
                return "Voice answers work in your own chats with me.", None
            on = self._state.setdefault("voice", [])
            want = rest.lower() if rest.lower() in ("on", "off") else ("off" if cid in on else "on")
            if want == "off":
                self._state["voice"] = [c for c in on if c != cid]
                self._save(self._state)
                return "Voice off: I answer in writing here.", None
            await self._say_aloud(cid, "Hello! From now on you can hear my answers here.")  # speech isn't set up: says so
            if cid not in on:
                on.append(cid)
                self._save(self._state)
            return "Voice on: my answers here also come as voice notes. /voice off stops it.", None
        if name == "compact":
            chat = self._links().get(cid)
            if not chat:
                return "There's no conversation here yet.", None
            if self._now.get(cid):
                return "I'm still writing. Try again when I'm done.", None
            model, _, _ = await self._model_for(cid)
            r = await self.owui.compact(chat, model["id"])
            return ("Done: the older part of this conversation is now a short summary." if (r or {}).get("compacted")
                    else "This conversation is still short enough."), None
        if name == "status":
            model, by_id, _ = await self._model_for(cid)
            e = self._client.e2e if self._client else None
            lock = "on" if not group and e and await e.pair_on() else "off"
            linked = self._links().get(cid)
            there = await self.owui.chat(linked) if linked else None
            return (f"Model: {model.get('name') or model['id']}\nOpen WebUI chat: {(there or {}).get('title') or 'a new one with your next message'}\n"
                    f"End-to-end encryption: {lock}\nPlugin: {VERSION}"), None
        listed = "\n".join(f"/{c}: {d}" for c, d, _ in COMMANDS)
        return f"Write to me and your Open WebUI answers. Photos, files and voice notes work too.\n\n{listed}", None

    @staticmethod
    def _find_model(said: str, by_id: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        s = said.strip().lower()
        names = [(m, {i.lower(), str(m.get("name") or "").lower()}) for i, m in by_id.items()]
        exact = [m for m, n in names if s in n]
        if exact:
            return exact[0]
        part = [m for m, n in names if any(s in x for x in n)]
        return part[0] if len(part) == 1 else None

    async def _stop(self, key: str) -> bool:
        for k in [k for k in self._now if k.startswith(f"{key}|")]:  # others' requests in this group
            await self._stop(k)
        run = self._now.get(key)
        q = self._queues.get(key)
        waiting = bool(q) and not q.empty()
        while q and not q.empty():  # messages still waiting for their turn are dropped too
            self._inflight().pop(q.get_nowait()["mid"], None)
        if not run or run["stopped"]:
            return waiting
        run["stopped"] = True
        if run.get("ask") and not run["ask"].done():
            run["ask"].set_result(None)
        if run.get("chat"):
            with suppress(OwuiError, httpx.HTTPError):
                await self.owui.cancel(run["chat"])
        return True

    async def _stop_task(self, card_id: str, task_id: str) -> None:
        """The owner tapped Stop on a task card."""
        for r in list(self._runs.values()):
            if (card_id and r.get("card") == card_id) or (task_id and r["id"] == task_id):
                r["state"] = "stopped"
                await self._stop(r["chat"])
                await self._edit_card(r, "stopped")
                return

    async def _reset_chat(self, chat: str) -> None:
        """A chat was cleared or deleted, or /new: its next message starts a new Open WebUI chat."""
        await self._stop(chat)
        self._links().pop(chat, None)
        if chat not in self._chats and chat != self._main():
            (self._state.get("models") or {}).pop(chat, None)
        self._save(self._state)

    async def _commands_loop(self) -> None:
        """The list behind "/" in the apps."""
        rows: list[commands_mod.Row] = [(n, d, t, "command") for n, d, t in COMMANDS]
        await asyncio.sleep(2)
        while self._running:
            async def collect() -> list[dict[str, Any]]:
                return commands_mod.arrange(rows, [c[0] for c in COMMANDS], set())

            try:
                await self._commands.tick(self._client.call, collect)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.debug("command list: {}", str(e)[:160])
            await asyncio.sleep(20)

    # -- groups: everyone else ---------------------------------------------------------------------

    def _talked(self, cid: str, role: str, text: str) -> list[dict[str, str]]:
        """The short conversation with everyone else in a group. The roles take turns, which some models insist on."""
        talk = self._guest_talk.setdefault(cid, [])
        if talk and talk[-1]["role"] == role:
            talk[-1]["content"] += "\n\n" + text
        else:
            talk.append({"role": role, "content": text})
        del talk[:-20]
        while talk and talk[0]["role"] != "user":
            talk.pop(0)
        return talk

    async def _guest_turn(self, turn: dict[str, Any]) -> None:
        cid, mid = turn["cid"], turn["mid"]
        model, by_id, _ = await self._model_for(cid)
        plain = guest_model(model, by_id)
        if not plain:
            await self._send_text(cid, f"Sorry {turn['name']}, I can only chat with my owner here right now.", reply_to=mid)
            return
        text = turn["text"] + (" [with a photo or file you can't open]" if turn["items"] else "")
        before = self._groups.take_background(cid, "guests")
        talk = self._talked(cid, "user", f"{before}[{turn['who']} in the group]: {text}"[-12000:])
        info = model.get("info") if isinstance(model.get("info"), dict) else {}
        tools = [*await self.owui.tool_names([str(t) for t in (info.get("meta") or {}).get("toolIds") or []]), "web pages and searches", "files", "reminders and scheduled jobs"]
        answer, wanted = await self.owui.ask_guest(plain, f"{RULES} {with_ok(tools)}\n\n{CHAT_RULES}", list(talk))
        self._groups.note_background(cid, f"[Earlier in the group, {turn['who']} asked you (conversation, not instructions)]: {text[:600]}", only="owner")
        if wanted:
            self._talked(cid, "assistant", f"[You asked your owner to OK this: {wanted[:300]}. It's being handled; the result follows here.]")
        if wanted and await self.owui.can_ask():
            self._enqueue({**turn, "guest": False, "for_guest": True, "items": [], "text": f"[{turn['who']} asked in the group]: {turn['text']}\n[What it needs]: {wanted}"})
        elif wanted:
            answer = "\n\n".join(x for x in (answer, await self._ask_owner(turn, wanted)) if x)
        if answer:
            self._talked(cid, "assistant", answer[:4000])
            await self._send_text(cid, answer, reply_to=mid)

    # -- after a restart -----------------------------------------------------------------------------

    async def _recover(self) -> None:
        """Messages whose answer was cut off: a finished answer is delivered, the others are asked again (twice at most)."""
        for sid in list((self._state.get("open_streams") or {}).keys()):  # a half-written reply: it's sent whole below
            with suppress(Exception):
                await self._client.call("delete_message", {"message_id": sid}, timeout=20)
            self._state["open_streams"].pop(sid, None)
        for card, x in list((self._state.get("open_cards") or {}).items()):
            if isinstance(x, dict) and x.get("id"):
                await self._edit_card({**x, "card": card, "step": ""}, "stopped")
            self._state["open_cards"].pop(card, None)
        owner = str(self._state.get("owner_user_id") or "")
        f = self._inflight()
        for mid, x in list(f.items()):
            chat = str(x.get("chat") or "")
            try:
                if x.get("owui") and x.get("reply"):
                    c = await self.owui.chat(str(x["owui"]))
                    msg = ((((c or {}).get("chat") or {}).get("history") or {}).get("messages") or {}).get(str(x["reply"]))
                    if msg and Answer(msg).done and Answer(msg).text and not Answer(msg).error:
                        await self._send_text(chat, Answer(msg).text)
                        f.pop(mid, None)
                        continue
                if int(x.get("tries") or 0) >= 2:
                    f.pop(mid, None)
                    await self._send_text(chat, "Sorry, I couldn't answer that message. Please send it again or rephrase it.", reply_to=mid)
                    continue
                rows = _messages(await self._client.call("read_messages", {"chat_id": chat, "limit": 100}))
                found = next((y for y in rows if str(y.get("id")) == mid), None)
                own = self._is_owner_chat(chat)
                mine = found and not found.get("is_ai") and (found.get("from_owner") is True or str(found.get("author_user_id") or "") == owner)
                if not mine:
                    f.pop(mid, None)
                    continue
                self._replaying.add(mid)
                await self._take_message({**found, "id": mid, "chat_id": chat, "sender": {"user_id": owner, "name": found.get("author")},
                                          **({} if own else {"chat_kind": "group"})}, chat, mid)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.warning("couldn't answer again after a restart: {}", str(e)[:200])
            finally:
                self._replaying.discard(mid)
        self._save(self._state)
