"""Starting, connecting and stopping, inside Open WebUI's server.

The function file in Open WebUI (function/bluechatbox.py) hands over its settings; this keeps one connection to
BlueChatBox open for the whole installation, also when Open WebUI runs as several processes.
"""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import httpx

from .base import _Log
from .bridge import CAPABILITIES, Bridge
from .client import (
    DEFAULT_BASE,
    BcbAuthError,
    BcbClient,
    BcbError,
    BcbRemovedError,
    account_removed,
    clear_state,
    greeting,
    is_connected_state,
    load_state,
    save_state,
    sign_up,
    state_dir,
)
from .owui import Owui, OwuiError, admin_name, owui_chat_owner

log = _Log("open_webui_bluechatbox")
LOCK_RETRY = 15.0
WATCH_SECONDS = 20.0
CLAIM_LOOK = 3.0
CONNECT_TITLE = "Connect BlueChatBox"
HELLO = "Hi! I'm your Open WebUI, now connected to BlueChatBox. What can I help you with?"
OFF_AND_ON = "Switch this function off and on again, and it connects with your account."
OLD_KEY = "Paste the API key once more; after that it isn't needed."


@dataclass(frozen=True)
class Settings:
    api_key: str = ""
    model: str = ""
    agent_name: str = "Open WebUI"
    streaming: bool = True
    groups: bool = True
    base_url: str = os.getenv("BLUECHATBOX_BASE_URL") or DEFAULT_BASE


async def _to_the_end(step: Any) -> Any:
    """Runs a step that makes something and notes it, also when new settings stop us in the middle: stopped between
    the two, the next start would make it again."""
    job = asyncio.ensure_future(step)
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        with suppress(Exception):
            await job
        raise


class RunLock:
    """One process at a time holds the connection. The system lets go of the lock when the process ends."""

    def __init__(self) -> None:
        self._f: Any = None

    def take(self) -> bool:
        if self._f:
            return True
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        f = open(d / "run.lock", "a+")
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        self._f = f
        return True

    def free(self) -> None:
        if self._f:
            with suppress(OSError):
                if os.name == "nt":
                    import msvcrt

                    self._f.seek(0)
                    msvcrt.locking(self._f.fileno(), msvcrt.LK_UNLCK, 1)
            self._f.close()
            self._f = None


def connect_text(state: dict[str, Any]) -> str:
    who = state.get("owui_name")
    return (
        f"## Chat with your Open WebUI from your phone\n\n"
        f"1. **[Open this link]({state.get('claim_uri')})** and press **Add Agent**.\n"
        f"2. That's it. Your Open WebUI says hello in BlueChatBox.\n\n"
        f"Already have the app? Enter this code in BlueChatBox under **Settings > AI agents**: `{state.get('claim_code')}`\n\n"
        f"It answers with your account here{f' ({who})' if who else ''}: your models, your tools and your permissions. "
        f"The link and the code are only for you: whoever adds it becomes the one this Open WebUI answers.\n\n"
        f"Changed your mind? Switch the BlueChatBox function off in **Settings > Functions**."
    )


class Service:
    """``report`` shows a line of status in the function's settings; ``active`` says whether the function is still on
    and which settings it has now (None when it's off). ``user`` is the admin who just switched it on, if that's why it
    starts; ``added`` is when the function was added."""

    def __init__(self, app: Any, settings: Settings, report: Any = None, active: Any = None, user: str = "", added: int = 0):
        self.app, self.s = app, settings
        self._user, self._added = user, added
        self._report_fn, self._active = report, active
        self._said = ""
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.ensure_future(self._main())

    async def stop(self) -> None:
        t, self._task = self._task, None
        if t and t is not asyncio.current_task():
            t.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await t

    async def _say(self, text: str) -> None:
        if text == self._said:
            return
        self._said = text
        if self._report_fn:
            try:
                await self._report_fn(text)
            except Exception as e:
                log.debug("status: {}", e)

    async def _main(self) -> None:
        lock = RunLock()
        try:
            while await self._look() != "off":
                if not lock.take():  # another process of this Open WebUI has it
                    await asyncio.sleep(LOCK_RETRY)
                    continue
                if not await self._until_changed():
                    return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("stopped: {}", e)
            await self._say(f"Stopped: {str(e)[:200]}")
        finally:
            lock.free()

    async def _until_changed(self) -> bool:
        """Runs the connection. True when it should start over with new settings, False when it's over."""
        job = asyncio.ensure_future(self._connected())
        try:
            while True:
                done, _ = await asyncio.wait({job}, timeout=WATCH_SECONDS)
                now = await self._look()
                if now == "off":
                    return False
                if now == "changed":
                    return True
                if done and job.exception():
                    raise job.exception()
                if done:  # nothing to do until the settings change
                    await asyncio.sleep(WATCH_SECONDS)
        finally:
            job.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await job

    async def _look(self) -> str:
        """The function may have been switched off or changed in another process of this Open WebUI."""
        try:
            now = await self._active() if self._active else self.s
        except Exception:
            return "same"
        if now is None:
            return "off"
        if now != self.s:
            self.s = now
            return "changed"
        return "same"

    async def _connected(self) -> None:
        wait = 5.0
        while True:
            key = self.s.api_key.strip()
            person = "" if key else await self._person(owui_chat_owner)
            if not key and await admin_name(person) is None:
                await self._say(OFF_AND_ON if person or not load_state() else f"Whose account was this? {OLD_KEY}")
                return
            owui = Owui(self.app, key, person)
            try:
                try:
                    await owui.check()
                except OwuiError as e:
                    if e.status in (401, 403):
                        await self._say(f"Open WebUI refused this API key ({str(e)[:120]}). Leave the key empty to connect without one."
                                        if key else f"{str(e)[:160]}. {OFF_AND_ON}")
                        return
                    raise
                state = load_state()
                if state and await account_removed(state):
                    log.info("{} was removed in BlueChatBox; connecting a new agent", state.get("agent_name"))
                    clear_state()
                    state = None
                person = await owui.user_id()
                if state and state.get("owui_user") != person:  # also after an update from 0.1, which didn't note it
                    state["owui_user"] = person
                    save_state(state)
                if state and state.get("added") != self._added:
                    state["added"] = self._added
                    save_state(state)
                if not is_connected_state(state):
                    state = await self._connect(owui, state, person)
                await self._say(f"Connected to {state.get('owner_name') or 'you'} as \"{state.get('agent_name')}\".")
                bridge = _running["bridge"] = Bridge(state, owui, self.s.model, self.s.streaming, self.s.groups)
                try:
                    wait = 5.0
                    await bridge.run()
                finally:
                    _running.pop("bridge", None)
                    await bridge.close()
            except asyncio.CancelledError:
                raise
            except BcbRemovedError as e:
                await self._say(f"{e} Turn this function off and on to connect again.")
                return
            except BcbAuthError as e:
                await self._say(str(e))
                clear_after = load_state()
                if clear_after and not is_connected_state(clear_after):
                    clear_state()  # never approved, and its sign-in ran out: the next start makes a new link
                return
            except (BcbError, OwuiError, httpx.HTTPError) as e:
                log.warning("{}; trying again in {}s", str(e)[:200], int(wait))
                await self._say(f"Not connected yet: {str(e)[:160]}. Trying again.")
                await asyncio.sleep(wait)
                wait = min(wait * 2, 600)
            finally:
                await owui.aclose()

    async def _person(self, chat_owner: Any) -> str:
        """Whose account it works with when there's no API key: the admin who switched it on, and it stays that one
        when another admin changes something or switches it off and on. It starts over, with a new contact, when somebody
        else switches it on before it was ever approved, or adds the function again after it was deleted."""
        state = load_state()
        if not state:
            return self._user
        # 0.1 didn't note whose key it had; the chat with the link was theirs.
        was = str(state.get("owui_user") or await chat_owner(state.get("connect_chat")) or "")
        if not self._user or was == self._user or (is_connected_state(state) and state.get("added", self._added) == self._added):
            return was
        log.info("switched on by someone else; connecting a new agent for them")
        clear_state()
        return self._user

    async def _sign_up(self, person: str) -> dict[str, Any]:
        base = self.s.base_url.rstrip("/")
        r = await sign_up(base, self.s.agent_name.strip() or "Open WebUI")
        creds, claim = r.get("credentials") or {}, r.get("claim") or {}
        state = {
            "base_url": base, "agent_id": r.get("agent_id"), "agent_name": r.get("name") or self.s.agent_name,
            "access_token": creds.get("access_token"), "refresh_token": creds.get("refresh_token"),
            "access_expires_at": time.time() + int(creds.get("expires_in") or 3600),
            "claim_code": claim.get("code"), "claim_uri": claim.get("claim_uri"),
            "owui_user": person, "owui_name": await admin_name(person) or "", "added": self._added,
        }
        save_state(state)
        return state

    async def _show_link(self, owui: Owui, state: dict[str, Any]) -> None:
        before = state.get("connect_chat")
        state["connect_chat"] = await owui.new_note_chat(CONNECT_TITLE, connect_text(state), before)
        save_state(state)
        if state["connect_chat"] != before:
            await owui.announce(state["connect_chat"], CONNECT_TITLE, "Click here for your link. One more step and it's on your phone.")

    async def _connect(self, owui: Owui, state: dict[str, Any] | None, person: str) -> dict[str, Any]:
        """Give this Open WebUI a BlueChatBox account and wait until its owner approves it."""
        if not (state and state.get("refresh_token") and state.get("claim_uri")):
            state = await _to_the_end(self._sign_up(person))
        await self._say(f"Open {state['claim_uri']} and press Add Agent (or enter {state['claim_code']} in BlueChatBox under Settings > AI agents). "
                        f"It works with {state.get('owui_name') or 'your'}{chr(39) + 's' if state.get('owui_name') else ''} account here. You'll also find this in your chats, as \"{CONNECT_TITLE}\".")
        try:
            await _to_the_end(self._show_link(owui, state))
        except OwuiError as e:
            log.info("no chat with the link: {}", e)
        client = BcbClient(state)
        try:
            began = time.time()
            with suppress(BcbError, httpx.HTTPError):
                await client.call("set_capabilities", CAPABILITIES, timeout=20)
            while True:
                try:
                    who = await client.call("whoami") or {}
                except httpx.HTTPError:
                    who = {}
                if who.get("claimed") and (who.get("owner") or {}).get("user_id"):
                    break
                with suppress(BcbError, httpx.HTTPError):  # already listening when the approval comes
                    await client.call("wait_for_messages", {"timeout_seconds": 1}, timeout=30)
                await asyncio.sleep(CLAIM_LOOK if time.time() - began < 1800 else 15.0)
            with suppress(BcbError, httpx.HTTPError):  # so the app doesn't say it can't see messages yet
                await client.call("wait_for_messages", {"timeout_seconds": 1}, timeout=30)
            owner = who["owner"]
            dm = await client.call("open_owner_dm") or {}
            state.update(owner_user_id=owner.get("user_id"), owner_chat_id=dm.get("chat_id"),
                         owner_name=owner.get("name") or owner.get("display_name") or owner.get("username") or "you")
            # The chat is new: listen from its very beginning, so nothing written before or right after the hello is missed.
            state["cursor"] = {state["owner_chat_id"]: 0}
            for k in ("claim_code", "claim_uri"):
                state.pop(k, None)
            save_state(state)
            with suppress(BcbError):
                await client.call("send_message", {"chat_id": state["owner_chat_id"], "content": greeting(dm, "plain", HELLO)})
        finally:
            await client.aclose()
        uname = str(owner.get("username") or "").lstrip("@")
        with suppress(OwuiError):
            if state.get("connect_chat"):
                await owui.new_note_chat(CONNECT_TITLE, (
                    f"## Connected\n\n**{state['owner_name']}**{f' (@{uname})' if uname else ''} approved \"{state['agent_name']}\". "
                    "This Open WebUI now answers them, and only them, in BlueChatBox.\n\n"
                    "Not you? Turn off the BlueChatBox function in Settings > Functions right away."), state["connect_chat"])
        return state


# -- called by the function file -----------------------------------------------------------------

_ATTR = "bluechatbox_service"
_running: dict[str, Bridge] = {}


async def use_tool(op: str, args: dict[str, Any], user: dict[str, Any], metadata: dict[str, Any]) -> str:
    """A call from the BlueChatBox tool (companion.py). Always a text for the model."""
    bridge = _running.get("bridge")
    if not bridge:
        return "BlueChatBox isn't connected right now."
    try:
        return await bridge.tool_request(op, args, user, metadata)
    except (BcbError, OwuiError, httpx.HTTPError, ValueError, TypeError) as e:
        return f"That didn't work: {str(e)[:300]}"


async def restart(app: Any, settings: Settings, report: Any = None, active: Any = None, user: str = "", added: int = 0) -> None:
    await stop(app)
    svc = Service(app, settings, report, active, user, added)
    setattr(app.state, _ATTR, svc)
    svc.start()


async def stop(app: Any) -> None:
    svc = getattr(app.state, _ATTR, None)
    if svc:
        setattr(app.state, _ATTR, None)
        await svc.stop()
