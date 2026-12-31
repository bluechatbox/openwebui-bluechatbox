"""Open WebUI's own web API, called inside the server as the owner.

Requests go straight to the app in this process (no port, no network), so they pass the same checks as any other
request of that person: their permissions, model access and limits apply. Without an API key, each request carries a
short-lived pass made here, the way Open WebUI runs its own automations for someone. It never leaves the server.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any

import httpx

log = logging.getLogger("open_webui_bluechatbox")
SESSION = "bluechatbox"
HOST = "open-webui.internal"
_DETAILS = re.compile(r"<details\b[^>]*>.*?</details>\s*", re.S | re.I)
_IMAGE = re.compile(r"!\[([^\]]*)\]\(((?:https?://[^)\s]*)?/api/v1/files/([0-9a-fA-F-]{36})/content[^)\s]*|data:image/[^)\s]+)\)")


def _not_ours(r: logging.LogRecord) -> bool:
    """httpx logs every request; the plugin's calls inside the server would fill Open WebUI's log."""
    return HOST not in r.getMessage()


logging.getLogger("httpx").addFilter(_not_ours)


class OwuiError(Exception):
    def __init__(self, text: str, status: int = 0):
        super().__init__(text)
        self.status = status


def _detail(r: httpx.Response) -> str:
    try:
        d = r.json()
        d = d.get("detail", d) if isinstance(d, dict) else d
        return d if isinstance(d, str) else json.dumps(d)[:300]
    except ValueError:
        return r.text[:300]


async def _config(key: str) -> Any:
    """One of Open WebUI's settings (its web API tells them only to a signed-in page, not to an API key)."""
    try:
        from open_webui.models.config import Config

        return await Config.get(key)
    except Exception:
        return None


async def admin_name(user_id: str) -> str | None:
    """The name of this admin, or None when the account is gone, archived or no longer an admin."""
    from open_webui.models.users import Users

    u = await Users.get_user_by_id(user_id) if user_id else None
    if u is None or u.role != "admin" or getattr(u, "archived_at", None):
        return None
    return str(u.name or u.email or "you")


async def owui_chat_owner(chat_id: Any) -> str:
    from open_webui.models.chats import Chats

    c = await Chats.get_chat_by_id(str(chat_id)) if chat_id else None
    return str(c.user_id) if c else ""


class _Pass(httpx.Auth):
    """Signs requests for one person, with a pass that is renewed before it runs out."""

    LIFE = 3600

    def __init__(self, user_id: str):
        self.user_id, self._token, self._until = user_id, "", 0.0

    async def async_auth_flow(self, request: httpx.Request):  # type: ignore[no-untyped-def]
        if time.time() > self._until:
            await self._make()
        request.headers["Authorization"] = f"Bearer {self._token}"
        r = yield request
        if r.status_code == 401:  # for example after a new password
            await self._make()
            request.headers["Authorization"] = f"Bearer {self._token}"
            yield request

    async def _make(self) -> None:
        from open_webui.models.auths import Auths
        from open_webui.utils.auth import create_token

        # Asked every time, so it ends when they are no longer an admin.
        auth = await Auths.get_auth_by_id(self.user_id) if await admin_name(self.user_id) else None
        if auth is None:
            raise OwuiError("The person who switched this function on is no longer an admin", 403)
        self._token = create_token(
            data={"id": self.user_id, "typ": "automation", "session_stamp": auth.session_stamp},
            expires_delta=timedelta(seconds=self.LIFE),
        )
        self._until = time.time() + self.LIFE / 2


class Owui:
    """As the owner of ``api_key``, or without one as ``user_id``."""

    def __init__(self, app: Any, api_key: str = "", user_id: str = ""):
        self.key, self._user = api_key, user_id
        self._http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url=f"http://{HOST}",
            headers={"User-Agent": "open-webui-bluechatbox", **({"Authorization": f"Bearer {api_key}"} if api_key else {})},
            auth=None if api_key else _Pass(user_id),
            timeout=httpx.Timeout(600.0),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _req(self, method: str, path: str, **kw: Any) -> Any:
        r = await self._http.request(method, path, **kw)
        if r.status_code >= 400:
            raise OwuiError(_detail(r) or f"HTTP {r.status_code}", r.status_code)
        try:
            return r.json()
        except ValueError:
            return None

    async def check(self) -> None:
        """Raises when Open WebUI doesn't let us in."""
        await self._req("GET", "/api/v1/users/user/settings")

    # -- models --------------------------------------------------------------------------------

    async def models(self) -> list[dict[str, Any]]:
        """The models in the owner's menu: hidden and switched-off ones left out."""
        out = []
        for m in (await self._req("GET", "/api/models") or {}).get("data") or []:
            info = m.get("info") if isinstance(m.get("info"), dict) else {}
            if not m.get("id") or (info.get("meta") or {}).get("hidden") or info.get("is_active") is False:
                continue
            out.append(m)
        return out

    async def settings(self) -> dict[str, Any]:
        try:
            ui = (await self._req("GET", "/api/v1/users/user/settings") or {}).get("ui")
        except OwuiError:
            ui = None
        return ui if isinstance(ui, dict) else {}

    async def pick_model(self, wanted: str, models: list[dict[str, Any]], ui: dict[str, Any]) -> dict[str, Any] | None:
        """The model asked for, else the owner's default, the server's default, or the first one."""
        by_id = {m["id"]: m for m in models}
        if wanted in by_id:
            return by_id[wanted]
        ids = [str(x) for x in ui.get("models") or []]
        ids += str(await _config("ui.default_models") or "").split(",")
        return next((by_id[i.strip()] for i in ids if i.strip() in by_id), models[0] if models else None)

    # -- chats ---------------------------------------------------------------------------------

    async def chat(self, chat_id: str) -> dict[str, Any] | None:
        """A chat, or None when it was deleted in Open WebUI."""
        try:
            return await self._req("GET", f"/api/v1/chats/{chat_id}")
        except OwuiError as e:
            if e.status in (401, 403, 404):
                return None
            raise

    async def new_note_chat(self, title: str, text: str, chat_id: str | None = None) -> str:
        """A chat with one message from the plugin (how to connect), updated in place when it exists."""
        mid, now = "bluechatbox-connect", int(time.time())
        msg = {"id": mid, "parentId": None, "childrenIds": [], "role": "assistant", "content": text, "done": True,
               "model": "BlueChatBox", "modelName": "BlueChatBox", "timestamp": now}
        chat = {"title": title, "models": [""], "history": {"currentId": mid, "messages": {mid: msg}}}
        if chat_id and await self.chat(chat_id):
            await self._req("POST", f"/api/v1/chats/{chat_id}/messages/{mid}", json={"content": text})
            return chat_id
        return (await self._req("POST", "/api/v1/chats/new", json={"chat": chat}))["id"]

    async def announce(self, chat_id: str, title: str, text: str) -> None:
        """Show the owner's open Open WebUI pages that this chat has a message: it appears in the sidebar at once, with
        a note on the screen that opens it. Only a help, so nothing depends on it."""
        try:
            from open_webui.socket.main import emit_to_users

            user = await self.user_id()
            for data in ({"type": "chat:list"}, {"type": "chat:completion", "data": {"done": True, "title": title, "content": text}}):
                await emit_to_users("events", {"chat_id": chat_id, "message_id": "bluechatbox-connect", "data": data}, [user])
        except Exception as e:
            log.debug("couldn't announce the chat: %s", e)

    async def delete_chat(self, chat_id: str) -> None:
        await self._req("DELETE", f"/api/v1/chats/{chat_id}")

    async def compact(self, chat_id: str, model: str) -> Any:
        return await self._req("POST", f"/api/v1/chats/{chat_id}/compact", json={"model": model})

    async def cancel(self, chat_id: str) -> None:
        await self._req("POST", f"/api/v1/chats/{chat_id}/runs/cancel")

    async def resolve(self, chat_id: str, message_id: str, call_id: str, action: str, answers: Any = None) -> None:
        body: dict[str, Any] = {"call_id": call_id, "action": action}
        if answers is not None:
            body["answers"] = answers
        await self._req("POST", f"/api/v1/chats/{chat_id}/messages/{message_id}/resolve", json=body)

    async def ask(self, model: dict[str, Any], text: str, system: str, files: list[dict[str, Any]], user_id: str, reply_id: str,
                  chat_id: str | None, parent_id: str | None, memory: bool = False,
                  params: dict[str, Any] | None = None, tools: list[str] | None = None, ask_first: bool = False,
                  join: bool = False) -> tuple[str, bool]:
        """Start an answer in a saved chat (a new one without ``chat_id``); returns the chat's id. The answer is then
        read from the chat as it's written (see bridge.py). ``ask_first``: no tools, only a way to ask the owner.
        ``join``: hand the message to the answer being written there, if it still is (then the second value is True)."""
        meta = ((model.get("info") or {}).get("meta") or {}) if isinstance(model.get("info"), dict) else {}
        caps = meta.get("capabilities") or {}
        # The code interpreter runs in the browser, so it can't be used from here.
        on = [f for f in meta.get("defaultFeatureIds") or [] if caps.get(f, True) and f != "code_interpreter"]
        docs = [f for f in files if f.get("type") != "image"]
        user = {"id": user_id, "parentId": parent_id, "childrenIds": [reply_id], "role": "user", "content": text,
                "timestamp": int(time.time()), "models": [model["id"]], **({"files": files} if files else {})}
        body: dict[str, Any] = {
            "model": model["id"], "stream": True, "session_id": SESSION, "id": reply_id, "parent_id": parent_id, "user_message": user,
            "messages": [*([{"role": "system", "content": system}] if system else []), {"role": "user", "content": text}],
            "features": {"memory": memory, **{f: True for f in on}}, "tool_ids": list(dict.fromkeys([*(meta.get("toolIds") or []), *(tools or [])])),
            "filter_ids": list(meta.get("defaultFilterIds") or []), "variables": self._variables(),
            "background_tasks": {"title_generation": True, "tags_generation": False, "follow_up_generation": False} if not chat_id else {},
        }
        if ask_first:
            body.update(tools=[ASK_OWNER], tool_ids=[], features={"memory": memory, "web_search": False, "image_generation": False, "code_interpreter": False})
        if join:
            body["queue"] = True
        if params:  # the owner's own settings, as Open WebUI's page sends them (tool permissions among them)
            body["params"] = params
        if docs:
            body["files"] = docs
        if chat_id:
            body["chat_id"] = chat_id
        r = await self._req("POST", "/api/chat/completions", json=body) or {}
        cid = r.get("chat_id") or chat_id
        if not cid:
            raise OwuiError("Open WebUI didn't start an answer")
        return str(cid), r.get("queued") is True

    async def can_ask(self) -> bool:
        """Whether this Open WebUI can hold a tool until it's approved (its tool permissions are on)."""
        return await _config("chat.tool_permissions.enable") is True

    async def may_allow_asking(self) -> bool:
        """Whether this key's account can turn tool permissions on."""
        try:
            return "ENABLE_TOOL_PERMISSIONS" in (await self._req("GET", "/api/v1/chats/config") or {})
        except OwuiError:
            return False

    async def allow_asking(self) -> None:
        """Turns tool permissions on. Tools keep running without a question wherever nobody chose to be asked, so the
        automatic mode, which would change that, stays off."""
        now = await self._req("GET", "/api/v1/chats/config")
        await self._req("POST", "/api/v1/chats/config", json={**now, "ENABLE_TOOL_PERMISSIONS": True, "ENABLE_TOOL_PERMISSIONS_AUTO": False})

    async def delete_message(self, chat_id: str, message_id: str) -> None:
        await self._req("DELETE", f"/api/v1/chats/{chat_id}/messages/{message_id}")

    def _variables(self) -> dict[str, str]:
        now = datetime.now().astimezone()
        return {"{{CURRENT_DATE}}": now.strftime("%Y-%m-%d"),
                "{{CURRENT_TIME}}": now.strftime("%H:%M:%S"), "{{CURRENT_DATETIME}}": now.strftime("%Y-%m-%d %H:%M:%S"),
                "{{CURRENT_WEEKDAY}}": now.strftime("%A"), "{{CURRENT_TIMEZONE}}": str(now.tzinfo or "")}

    async def ask_guest(self, model_id: str, system: str, history: list[dict[str, str]]) -> tuple[str, str]:
        """The answer, and what the model wants the owner to be asked, if anything."""
        r = await self._req("POST", "/api/chat/completions", json=guest_payload(model_id, system, history)) or {}
        if r.get("error"):
            raise OwuiError(str(r["error"])[:300])
        msg = ((r.get("choices") or [{}])[0]).get("message") or {}
        wanted = ""
        for call in msg.get("tool_calls") or []:
            wanted = wanted or _wanted(call.get("function") or {})
        return clean(str(msg.get("content") or ""))[0], wanted

    # -- automations ---------------------------------------------------------------------------

    async def automation(self, i: str) -> dict[str, Any]:
        return await self._req("GET", f"/api/v1/automations/{i}")

    async def automation_runs(self, i: str) -> list[dict[str, Any]]:
        return await self._req("GET", f"/api/v1/automations/{i}/runs", params={"limit": 10}) or []

    async def toggle_automation(self, i: str) -> None:
        await self._req("POST", f"/api/v1/automations/{i}/toggle")

    async def delete_automation(self, i: str) -> None:
        await self._req("DELETE", f"/api/v1/automations/{i}/delete")

    async def tool_names(self, ids: list[str]) -> list[str]:
        """The names of some tools, with what they're for."""
        if not ids:
            return []
        try:
            rows = await self._req("GET", "/api/v1/tools/") or []
        except OwuiError:
            return []
        out = []
        for t in rows:
            if t.get("id") in ids and t.get("is_active") is not False:
                about = re.sub(r"\s+", " ", str((t.get("meta") or {}).get("description") or "")).strip()
                out.append(f"{t.get('name')} ({about[:120]})" if about else str(t.get("name")))
        return out[:20]

    # -- the tool for the model (companion.py) -----------------------------------------------------

    async def install_tool(self, tool_id: str, source: str, mark: str, fresh: bool) -> bool:
        """Adds or updates the plugin's own tool; False when it isn't there to be used (switched off, or the id is
        someone else's tool, which is left alone). ``fresh``: the source is the one put there last time."""
        try:
            there = await self._req("GET", f"/api/v1/tools/id/{tool_id}")
        except OwuiError as e:
            if e.status != 404:
                raise
            there = None
        if there and mark not in str(there.get("content") or ""):
            return False
        if there and there.get("is_active") is False:
            return False
        form = {"id": tool_id, "name": "BlueChatBox", "content": source,
                "meta": {"description": "What your model can do in BlueChatBox. Added by the BlueChatBox function."}}
        if not there:
            await self._req("POST", "/api/v1/tools/create", json=form)
        elif not fresh:
            await self._req("POST", f"/api/v1/tools/id/{tool_id}/update", json=form)
        return True

    async def user_id(self) -> str:
        """Whose account this works with."""
        if not self.key:
            return self._user
        from open_webui.models.users import Users

        u = await Users.get_user_by_api_key(self.key)
        return str(u.id) if u else ""

    # -- files and voice -----------------------------------------------------------------------

    async def upload(self, f: dict[str, Any]) -> dict[str, Any]:
        """Put a file from the owner into Open WebUI, as if it were attached there."""
        image = f["mime"].startswith("image/")
        r = await self._req("POST", "/api/v1/files/", params={"process": str(not image).lower(), "process_in_background": "false"},
                            files={"file": (f["name"], f["data"], f["mime"])})
        if (r or {}).get("error"):
            raise OwuiError(str(r["error"]))
        base = {"id": r["id"], "url": r["id"], "name": f["name"], "content_type": f["mime"], "size": len(f["data"]), "status": "uploaded"}
        if image:
            return {"type": "image", **base}
        return {"type": "file", "file": r, "collection_name": (r.get("meta") or {}).get("collection_name") or "", **base}

    async def transcribe(self, f: dict[str, Any]) -> str:
        r = await self._req("POST", "/api/v1/audio/transcriptions", files={"file": (f["name"], f["data"], f["mime"])})
        return str((r or {}).get("text") or "").strip()

    async def speak(self, text: str) -> tuple[bytes, str]:
        """Open WebUI's text-to-speech: (sound, type)."""
        r = await self._http.post("/api/v1/audio/speech", json={"input": text})
        if r.status_code in (404, 503):
            raise OwuiError("speech isn't set up in Open WebUI yet: choose a text-to-speech engine in Settings > Audio", r.status_code)
        if r.status_code >= 400:
            raise OwuiError(_detail(r), r.status_code)
        return r.content, (r.headers.get("content-type") or "").split(";")[0]

    async def download(self, file_id: str, cap: int) -> tuple[bytes, str, str]:
        r = await self._http.get(f"/api/v1/files/{file_id}/content")
        if r.status_code != 200:
            raise OwuiError(_detail(r), r.status_code)
        if len(r.content) > cap:
            raise OwuiError(f"it is over {cap // 1048576} MB")
        info = {}
        try:
            info = await self._req("GET", f"/api/v1/files/{file_id}") or {}
        except OwuiError:
            pass
        name = str((info.get("meta") or {}).get("name") or info.get("filename") or "file")
        return r.content, name, (r.headers.get("content-type") or "").split(";")[0]


# The one thing the model can do for people other than the owner. It isn't an Open WebUI tool: the plugin reads the call
# and asks the owner.
ASK_OWNER = {"type": "function", "function": {
    "name": "ask_owner", "description": "Ask your owner to OK something this person wants that needs a tool.",
    "parameters": {"type": "object", "properties": {"request": {"type": "string", "description": "What you'd do, starting with a verb, such as: look up flights to Denver for Friday"}},
                   "required": ["request"]}}}


def _wanted(call: dict[str, Any]) -> str:
    """What a call to ask_owner asks for; "" for any other call, or one still being written."""
    if call.get("name") != "ask_owner":
        return ""
    try:
        return str(json.loads(call.get("arguments") or "{}").get("request") or "").strip()
    except (ValueError, AttributeError):
        return ""


def guest_payload(model_id: str, system: str, history: list[dict[str, str]]) -> dict[str, Any]:
    """People other than the owner, in a group: no saved chat, no session and our own tool list, which is how Open
    WebUI turns off its built-in tools and everyone else's."""
    return {"model": model_id, "stream": False, "tools": [ASK_OWNER], "tool_ids": [], "files": [], "features": {"memory": False, "web_search": False,
            "image_generation": False, "code_interpreter": False},
            "messages": [{"role": "system", "content": system}, *history]}


def guest_model(model: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> str:
    """For people other than the owner: a model with knowledge, skills or its own instructions attached is replaced by
    the plain model under it, so nothing of the owner's is read out to a group. "" when there's no plain one."""
    for _ in range(5):
        info = model.get("info") if isinstance(model.get("info"), dict) else {}
        meta = info.get("meta") or {}
        if not (meta.get("knowledge") or meta.get("skillIds") or (info.get("params") or {}).get("system") or info.get("base_model_id")):
            return str(model["id"])
        nxt = by_id.get(str(info.get("base_model_id") or ""))
        if not nxt:
            return ""
        model = nxt
    return ""


# -- reading an answer -------------------------------------------------------------------------


def clean(text: str) -> tuple[str, list[tuple[str, str]]]:
    """An answer's text without its thinking, and the pictures in it as (id or data link, name)."""
    pics: list[tuple[str, str]] = []

    def pic(m: re.Match) -> str:
        pics.append((m.group(3) or m.group(2), m.group(1)))
        return ""

    text = _IMAGE.sub(pic, _DETAILS.sub("", text or ""))
    text = re.sub(r"<details\b.*\Z", "", text, flags=re.S | re.I)  # thinking still being written
    return text.strip(), pics


def _message_text(item: dict[str, Any]) -> str:
    return "".join(str(p.get("text") or "") for p in item.get("content") or [] if isinstance(p, dict) and p.get("type") == "output_text")


class Answer:
    """One look at an answer being written."""

    def __init__(self, msg: dict[str, Any]):
        out = msg.get("output") if isinstance(msg.get("output"), list) else []
        said = [t for t in (_message_text(x).strip() for x in out if x.get("type") == "message") if t]
        self.text, self.pictures = clean("\n\n".join(said) if said else str(msg.get("content") or ""))
        self.done = bool(msg.get("done"))
        err = msg.get("error")
        self.error = ""
        if err:
            self.error = str((err.get("content") or err.get("message") or err) if isinstance(err, dict) else msg.get("content") or "something went wrong")
        self.files = [f for f in msg.get("files") or [] if isinstance(f, dict)]
        answered = {x.get("call_id") for x in out if x.get("type") == "function_call_output"}
        calls = [x for x in out if x.get("type") == "function_call" and (x.get("call_id") or x.get("id")) not in answered]
        self.waiting = next((x for x in calls if x.get("status") in ("pending", "requires_approval") and not x.get("approved")), None)
        self.wanted = next((w for w in (_wanted(x) for x in out if x.get("type") == "function_call") if w), "")
        self.tool = str(calls[-1].get("name") or "") if calls and not self.waiting else ""
        self.thinking = bool(out) and out[-1].get("type") == "reasoning" and out[-1].get("status") != "completed"
