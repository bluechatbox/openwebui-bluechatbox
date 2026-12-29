"""What the model can do in BlueChatBox (the calls from companion.py), starting side chats, and asking the owner to OK
what someone else asked for in a group.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from contextlib import suppress
from typing import Any
from urllib.parse import urlparse

import httpx

from .base import _messages
from .client import BcbError
from .groups import hints
from .owui import OwuiError
from .text import bcb_bullets, card_text, cut, message_id, parse_attachments, split_text
from .voice import speakable, voice_note

ASKED = "I've asked my owner. I'll do it once they OK it."

OFFER = (
    "You just got a card for a whole request from a group. Open WebUI can also show you each action by itself before it runs. "
    "That needs tool permissions, a setting in your Open WebUI that's off now. Turn it on? In your own chats, tools keep "
    "working as they do now."
)


class Actions:
    """Part of Bridge (bridge.py)."""

    async def _start_side_chat(self, from_chat: str, title: str, first: str, question: str = "") -> str:
        if not self._side_on:
            raise BcbError("Side chats aren't available for this BlueChatBox account yet.")
        title, first = cut(title, 60), (first or "").strip()
        if not title or not first:
            raise BcbError("title and first_message are required")
        if self._new_chats_mode == "off":
            raise BcbError("Your owner has turned off chats started by you. Carry on in this chat.")
        if self._new_chats_mode == "allowed":
            return await self._create_side_chat(title, first, None)
        ask = (question or "").strip() or f'Shall I move this to a new chat, "{title}"?'
        mid = await self._send_text(from_chat, cut(ask, 500), ["Move", "Stay here"])
        if not mid:
            raise BcbError("Couldn't ask your owner")
        side = self._side()
        now = time.time()
        for k in [k for k, v in side["asks"].items() if now - float((v or {}).get("at") or 0) > 86400]:
            side["asks"].pop(k, None)
        side["asks"][mid] = {"title": title, "first": first[:3900], "chat": from_chat, "at": now}
        self._save(self._state)
        return ("Your owner got Move / Stay here buttons with your question. If they tap Move, the new chat starts with "
                "your first_message and you'll be told. Don't repeat the question or mention the buttons: reply exactly "
                "[SILENT] unless you have something else to say.")

    async def _create_side_chat(self, title: str, first: str, approval: str | None) -> str:
        args: dict[str, Any] = {"title": title, "first_message": split_text(bcb_bullets(first))[0]}
        if approval:
            args["approval_message_id"] = approval
        try:
            r = await self._client.call("new_chat", args)
        except BcbError as e:
            if re.search(r"ask first", str(e), re.I):
                self._new_chats_mode = "ask"
            raise
        cid = str((r or {}).get("chat_id") or "")
        if not cid:
            raise BcbError("BlueChatBox did not return the new chat")
        self._chats[cid] = {"chat_id": cid, "is_main": False, "title": title, "created_by": "agent"}
        side = self._side()
        side["titled"].append(cid)
        side["context"][cid] = f"[You started this chat, \"{title}\", from another chat with your owner, and opened it with: \"{cut(first, 800)}\"]"
        self._save(self._state)
        return f'Started "{title}" with your first message. Continue the topic there when your owner writes in it.'

    async def _answer_move(self, cid: str, text: str, ask_id: str) -> bool:
        """The owner tapped Move or Stay here under "Shall I start a new chat?". True when that's all there was to do."""
        side = self._side()
        tapped = re.sub(r"\s+", " ", text).strip().lower()
        if ask_id not in side["asks"] or side["asks"][ask_id].get("chat") != cid or tapped not in ("move", "stay here"):
            return False
        ask = side["asks"].pop(ask_id)
        self._save(self._state)
        if tapped != "move":
            return False  # the model carries on here
        try:
            await self._create_side_chat(ask["title"], ask["first"], ask_id)
            self._note(cid, f"[Your owner tapped Move: the new chat \"{ask['title']}\" is started and your first message is there.]")
        except Exception as e:
            self.logger.warning("new chat: {}", str(e)[:200])
            await self._send_text(cid, "I couldn't start the new chat, so let's carry on here.")
        return True

    async def _ask_owner(self, turn: dict[str, Any], request: str, own: bool = False) -> str:
        """Something asked for in a group needs a tool, and this Open WebUI can't hold a single tool until it's approved: the
        owner gets a card for the request as a whole. ``own``: the owner asked. Returns what to say in the group."""
        chat, mid, name = turn["cid"], turn["mid"], turn["name"]
        request = cut(request, 600)
        r = await self._client.call("ask_owner", {
            # The OK lets the model use any of its tools for this request, so it's marked as able to change things and
            # reach the internet: the owner can allow it once, never "always".
            "chat_id": chat, "requester_id": str((turn["m"].get("sender") or {}).get("user_id") or ""), "tool": "use_tools",
            "destructive": True, "open_world": True, "summary": cut(request if own else f"{name}: {request}", 300),
            "details": f"{turn['who']} asked in the group: \"{cut(turn['text'], 1500)}\"\nThe agent wants to: {request}"[:4000],
            **({"confirm": True} if own else {}),
        })
        d = str((r or {}).get("decision") or "")
        if d == "allowed" and own and (r or {}).get("reason") == "owner":  # a server that can't show a card to confirm on
            return "I can't ask for your OK here right now. Please ask me in our own chat."
        if d == "allowed":
            self._approved_turn(turn, request)
            return ""
        if d == "pending" and (r or {}).get("request_id"):
            async def settle(ok: Any) -> None:
                if ok is True:
                    self._approved_turn(turn, request)
                    return
                if own:
                    say = "I didn't get your OK in time, so I left it." if ok == "expired" else ""
                else:
                    why = "didn't get to that in time" if ok == "expired" else "didn't OK that"
                    say = f"Sorry {name}, my owner {why}, so I can't do it."
                if say:
                    with suppress(Exception):
                        await self._send_text(chat, say, reply_to=mid)

            self._groups.wait_for(str(r["request_id"]), settle)
            if not self._state.get("offered_cards"):
                self._spawn(self._offer_cards())
            return "" if own else ASKED
        return "" if own else f"Sorry {name}, my owner doesn't allow that."

    async def _offer_cards(self) -> None:
        """Once: the owner can have a card for each action instead of one for the whole request."""
        self._state["offered_cards"] = True
        self._save(self._state)
        if not await self.owui.may_allow_asking():
            return
        said = await self._question(self._main(), OFFER, ["Turn on", "Not now"], 7 * 86400)
        if said == "Turn on":
            try:
                await self.owui.allow_asking()
                await self._send_text(self._main(), "Done. In groups you now OK each action on its own card.")
            except (OwuiError, httpx.HTTPError) as e:
                await self._send_text(self._main(), f"That didn't work: {cut(str(e), 200)}. You can turn on tool permissions in Open WebUI's settings.")

    async def _card(self, run: dict[str, Any], tool: str, args: Any) -> bool | None:
        """The owner OKs one exact tool call from a group on a card. None: it was settled some other way."""
        turn, own = run["turn"], not run["turn"].get("for_guest")
        chat = turn["cid"]
        shown = f"{tool} {json.dumps(args, ensure_ascii=False, sort_keys=True)}"
        if len(shown) > 4000:  # the owner has to be able to see all of it
            return False
        try:
            r = await self._client.call("ask_owner", {
                "chat_id": chat, "requester_id": str((turn["m"].get("sender") or {}).get("user_id") or ""), "tool": tool[:100],
                "summary": cut(shown, 300), "details": shown, **hints(tool), **({"confirm": True} if own else {}),
            }) or {}
        except (BcbError, httpx.HTTPError) as e:  # can't be asked: then it isn't used
            self.logger.warning("couldn't ask the owner: {}", str(e)[:200])
            return False
        if r.get("decision") == "allowed":
            return not (own and r.get("reason") == "owner")
        if r.get("decision") != "pending" or not r.get("request_id"):
            return False
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._groups.wait_for(str(r["request_id"]), lambda ok: None if fut.done() else fut.set_result(ok))
        run["ask"] = fut
        if not own and not run.get("told"):
            run["told"] = True
            await self._send_text(chat, ASKED, reply_to=turn["mid"])
        ends = time.time() + 3900  # cards run out within an hour
        try:
            while time.time() < ends:
                done, _ = await asyncio.wait({fut}, timeout=5)
                if done:
                    return fut.result() is True
                if not await self._still_waiting(run):  # answered in Open WebUI instead
                    return None
            return False
        finally:
            run.pop("ask", None)

    def _approved_turn(self, turn: dict[str, Any], request: str) -> None:
        """What the owner just OK'd, done in the owner's conversation for that group, with the tools."""
        self._enqueue({**turn, "guest": False, "approved": True, "items": [], "text": (
            f"[Your owner OK'd a request from {turn['who']} in this group. Do exactly this with your tools, then answer them in "
            f"the group: {request}]\n[{turn['who']} asked]: {turn['text']}")})

    async def _say_aloud(self, chat: str, text: str, asked: bool = False) -> str:
        """Sends a text as a voice note."""
        text = speakable(text)
        if not text:
            return "There was nothing to say aloud."
        await self._show_status(chat, "Recording a voice note")
        data, mime = await self.owui.speak(text)
        data, name, mime = await voice_note(data, mime)
        r = await self._client.call("send_file", {"chat_id": chat, "filename": name, "data_base64": base64.b64encode(data).decode(),
                                                  "mime_type": mime}, timeout=120)
        if not self._is_owner_chat(chat):
            self._groups.note_sent(chat, message_id(r))
        return "Sent as a voice note. Don't repeat it in text: reply exactly [SILENT] unless there's more to say." if asked else ""

    def _slim(self, m: dict[str, Any]) -> dict[str, Any]:
        text, items = parse_attachments(str(m.get("content") or ""))
        card = card_text(m)
        text = f"{text}\n{card}" if card and text else (card or text)
        out = {"id": m.get("id") or m.get("message_id"), "seq": m.get("seq"), "time": m.get("created_at"),
               "author": m.get("author") or (m.get("sender") or {}).get("name"), "from_you": bool(m.get("is_ai")),
               "text": text or (f"[{len(items)} attachment{'s' if len(items) > 1 else ''}]" if items else "")}
        if m.get("reply_to"):
            out["reply_to"] = m["reply_to"]
        if m.get("pinned"):
            out["pinned"] = True
        return out

    async def tool_request(self, op: str, args: dict[str, Any], user: dict[str, Any], metadata: dict[str, Any]) -> str:
        c = self._client
        if not c or not self._running:
            raise BcbError("BlueChatBox isn't connected right now.")
        # Only the account whose API key the plugin has: other people on this Open WebUI can't use the owner's chats.
        if not user.get("id") or user["id"] != await self.owui.user_id():
            raise BcbError("This tool works only for the person who connected BlueChatBox.")
        run = next((r for r in self._now.values() if r["reply"] == metadata.get("message_id")), None)
        if op == "send":
            if run:
                raise BcbError("You're in a BlueChatBox chat already: just answer.")
            if not str(args.get("text") or "").strip():
                raise BcbError("Give a text.")
            await self._send_text(self._main(), str(args["text"])[:8000])
            self._note(self._main(), f"[From another chat in Open WebUI, you sent your owner this message here: {cut(str(args['text']), 600)}]")
            return "Sent to your owner's phone."
        if not run:
            raise BcbError("This tool works only in a BlueChatBox chat. Outside one, use bluechatbox_send.")
        chat = run["cid"]
        owner_chat = self._is_owner_chat(chat)
        group = not owner_chat
        if op == "voice_note":
            return await self._say_aloud(chat, str(args.get("text") or ""), asked=True)
        if op == "react":
            mid = str(args.get("message_id") or self._last_inbound.get(chat) or "")
            if not mid:
                raise BcbError("There's no message to react to yet. Give a message_id.")
            if group and not self._groups.in_group(chat, mid):
                raise BcbError("You can only react to messages in this group here.")
            await c.call("react_to_message", {"message_id": mid, "emoji": str(args.get("emoji") or "👍"), **({"remove": True} if args.get("remove") else {})})
            return "Reaction removed." if args.get("remove") else f"Reacted with {args.get('emoji')}."
        if op == "read":
            limit = min(max(int(args.get("limit") or 20), 1), 100)
            before = int(args.get("before") or 0)
            r = await c.call("read_messages", {"chat_id": chat, "limit": min(100, limit * 4), **({"before_seq": before} if before > 0 else {})})
            msgs = [self._slim(m) for m in _messages(r) if m.get("type") != "edit"][-limit:]
            return json.dumps({"messages": msgs, "note": "Oldest first; from_you marks your own messages. Pass before=<seq of the oldest> to read further back."})
        if op == "search":
            q = str(args.get("query") or "").strip()
            if not q:
                raise BcbError("Give some words to look for.")
            limit = min(max(int(args.get("limit") or 10), 1), 50)
            e = c.e2e
            if owner_chat and e and await e.pair_on():
                # An encrypted chat can't be searched on the server: read it back here (decrypted) and match every word.
                words = q.lower().split()
                found: list[dict[str, Any]] = []
                before = 0
                for _ in range(10):
                    r = await c.call("read_messages", {"chat_id": chat, "limit": 100, **({"before_seq": before} if before else {})})
                    rows = [m for m in _messages(r) if m.get("type") != "edit"]
                    found += [m for m in reversed(rows) if all(w in str(m.get("content") or "").lower() for w in words)]
                    seqs = [int(m.get("seq") or 0) for m in rows if m.get("seq")]
                    if len(found) >= limit or len(_messages(r)) < 100 or not seqs:
                        break
                    before = min(seqs)
                items = [self._slim(m) for m in found[:limit]]
            else:
                r = await c.call("search_messages", {"query": q[:200], "chat_id": chat, "limit": limit})
                items = [self._slim({**m, "id": m.get("message_id") or m.get("id")}) for m in ((r or {}).get("results") or (r or {}).get("messages") or [])]
            return json.dumps(items) if items else "No messages found."
        if op == "edit":
            if not args.get("message_id") or not str(args.get("text") or "").strip():
                raise BcbError("Give message_id and the whole new text.")
            await c.call("edit_message", {"message_id": str(args["message_id"]), "content": bcb_bullets(str(args["text"]))})
            return "Edited."
        if op == "delete":
            await c.call("delete_message", {"message_id": str(args.get("message_id") or "")})
            return "Deleted."
        if op == "pin":
            await c.call("pin_message", {"message_id": str(args.get("message_id") or ""), **({"unpin": True} if args.get("unpin") else {})})
            return "Unpinned." if args.get("unpin") else "Pinned."
        if op == "pins":
            r = await c.call("read_messages", {"chat_id": chat, "limit": 100})
            pinned = [self._slim(m) for m in _messages(r) if m.get("pinned")]
            return json.dumps(pinned) if pinned else "Nothing is pinned in the last 100 messages."
        if op == "poll":
            question = str(args.get("question") or "").strip()
            options = [str(x).strip() for x in (args.get("options") or []) if str(x).strip()]
            if not question or len(options) < 2:
                raise BcbError("A poll needs a question and at least two options.")
            hours = float(args.get("duration_hours") or 0)
            steps = [(1, "1h"), (4, "4h"), (8, "8h"), (24, "24h"), (72, "3d"), (168, "1w")]
            ends = next((s for h, s in steps if hours <= h), "1w") if hours else None
            r = await c.call("create_poll", {"chat_id": chat, "question": question[:300], "options": options[:10],
                                             **({"multiple": True} if args.get("multiple") else {}), **({"ends_after": ends} if ends else {})})
            if group:
                self._groups.note_sent(chat, message_id(r))
            return f"Poll posted (message id {message_id(r)})." + (" Polls take up to 10 options; extra ones were dropped." if len(options) > 10 else "")
        if op == "poll_vote":
            raw = args.get("options")
            ids = sorted({int(n) for n in (raw if isinstance(raw, list) else [raw]) if str(n).isdigit() and 1 <= int(n) <= 10})
            if not args.get("message_id") or not ids:
                raise BcbError("Give the poll's message_id and the option numbers (1-based).")
            await c.call("vote_poll", {"message_id": str(args["message_id"]), "option_ids": ids})
            return f"Voted for option {', '.join(map(str, ids))}."
        if op == "set_title":
            if not self._is_side_chat(chat):
                raise BcbError("Only a side chat can be renamed this way (you're not in one).")
            t = cut(str(args.get("title") or ""), 60)
            if not t:
                raise BcbError("Give a title.")
            await c.call("set_chat_title", {"chat_id": chat, "title": t})
            self._chats.setdefault(chat, {"chat_id": chat})["title"] = t
            return f'This chat is now called "{t}".'
        if op == "set_about":
            await c.call("set_about", {"about": str(args.get("about") or "")[:300]})
            return "About line updated." if args.get("about") else "About line cleared."
        if op == "set_avatar":
            u = urlparse(str(args.get("url") or ""))
            if u.scheme != "https" or not u.hostname:
                raise BcbError("Give a public https image URL.")
            await c.call("set_avatar", {"url": u.geturl()})
            return "Profile picture updated. Your owner has been told and can undo it."
        if op == "report_issue":
            title = str(args.get("title") or "").strip()[:200]
            if not title:
                raise BcbError("Give a title.")
            await c.call("report_issue", {"kind": "suggestion" if args.get("kind") == "suggestion" else "bug", "title": title,
                                          **({"details": str(args["details"])[:3500]} if args.get("details") else {}),
                                          **({"where": str(args["where"])[:200]} if args.get("where") else {})})
            return "Sent to the BlueChatBox team."
        if op == "new_chat":
            if not owner_chat:
                raise BcbError("New chats can be started only from a chat with your owner.")
            return await self._start_side_chat(chat, str(args.get("title") or ""), str(args.get("first_message") or ""),
                                               str(args.get("question") or ""))
        raise BcbError(f"Unknown request {op}")
