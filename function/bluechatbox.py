"""
title: BlueChatBox
author: BlueChatBox
author_url: https://bluechatbox.com
project_url: https://github.com/bluechatbox/openwebui-bluechatbox
description: Chat with your Open WebUI from your phone: iPhone, Android, Mac and the web, with live answers, photos, files, voice notes and end-to-end encryption. Switched on, it works with your account: your models, tools and permissions. Nobody can write to it before you add it in BlueChatBox.
version: 0.2.0
license: MIT
required_open_webui_version: 0.14.0
"""

# The code is the package open-webui-bluechatbox (https://pypi.org/project/open-webui-bluechatbox), in exactly the
# version below. It's installed the way Open WebUI installs any function's requirements, but only when the function
# is on, and tried again when there's no network: a failed "requirements:" line would switch the function off.

import asyncio
import importlib
import logging
import sys

from pydantic import BaseModel, Field

PACKAGE, MODULE, VERSION = "open-webui-bluechatbox", "open_webui_bluechatbox", "0.2.0"
log = logging.getLogger("open_webui_bluechatbox")


def _load():
    def find():
        try:
            m = importlib.import_module(MODULE)
        except ImportError:
            return None
        if m.__version__ == VERSION:
            return m
        for name in [n for n in sys.modules if n == MODULE or n.startswith(MODULE + ".")]:
            del sys.modules[name]
        return None

    m = find()
    if m is None:
        from open_webui.utils.plugin import install_frontmatter_requirements

        install_frontmatter_requirements(f"{PACKAGE}=={VERSION}")
        importlib.invalidate_caches()
        m = find()
    if m is None:
        raise RuntimeError(f"{PACKAGE} {VERSION} isn't installed. Run: pip install {PACKAGE}=={VERSION}")
    return m


class Event:
    class Valves(BaseModel):
        api_key: str = Field(
            default="",
            title="Open WebUI API key (optional)",
            description="Leave it empty: it works with the account of the admin who switched this function on. With a key, it works with that key's account.",
            json_schema_extra={"input": {"type": "password"}},
        )
        model: str = Field(default="", title="Model", description="Its ID. Empty: your default model. In BlueChatBox, /model changes it per chat.")
        agent_name: str = Field(default="Open WebUI", title="Name in BlueChatBox", description="Used when it connects for the first time.")
        streaming: bool = Field(default=True, title="Live answers", description="Show answers while they're being written.")
        groups: bool = Field(default=True, title="Answer others in groups", description="Without your tools, memory, notes or knowledge.")
        status: str = Field(default="", title="Status", description="Filled in by BlueChatBox. Close and reopen these settings to see it change.")

    def __init__(self):
        self.valves = self.Valves()
        self._id = None
        self._user = ""
        self._starting = None

    async def event(self, event: dict, __event_name__: str = "", __id__: str = "", __app__=None) -> None:
        name = __event_name__ or event.get("event") or ""
        self._id = __id__ or self._id
        mine = (event.get("subject") or {}).get("id") == self._id
        if name == "system.startup.completed" or (mine and name in ("function.enabling", "function.enabled", "function.updated", "function.valves_updated")):
            if name == "function.enabling":
                return  # "enabled" follows
            if name == "function.enabled":
                self._user = str((event.get("actor") or {}).get("id") or "")  # its messages are answered with this account
            await self._start(__app__)
        elif name == "system.shutdown.started" or (mine and name in ("function.disabling", "function.deleted")):
            await self._stop(__app__)

    async def _start(self, app) -> None:
        if await self._settings() is None:
            return  # saved while it's off
        old = getattr(app.state, "bluechatbox_starting", None)
        if old:
            old.cancel()
        app.state.bluechatbox_starting = asyncio.create_task(self._run(app))

    async def _run(self, app) -> None:
        wait = 15
        while True:
            try:
                m = await asyncio.to_thread(_load)
                break
            except Exception as e:
                log.warning("BlueChatBox: %s; trying again in %ss", str(e)[:200], wait)
                await self._report(f"Couldn't install {PACKAGE} {VERSION}: {str(e)[:150]}. Trying again.")
                await asyncio.sleep(wait)
                wait = min(wait * 2, 900)

        async def active():
            v = await self._settings()
            return None if v is None else m.Settings(
                api_key=v.api_key, model=v.model, agent_name=v.agent_name, streaming=v.streaming, groups=v.groups)

        from open_webui.models.functions import Functions

        now, f = await active(), await Functions.get_function_by_id(self._id)
        if now is not None and f:
            await m.restart(app, now, self._report, active, user=self._user, added=f.created_at)

    async def _stop(self, app) -> None:
        t = getattr(app.state, "bluechatbox_starting", None)
        if t:
            t.cancel()
        m = sys.modules.get(MODULE)
        if m:
            await m.stop(app)

    async def _settings(self):
        """The settings as they are now, or None when the function is off (also from another server process)."""
        from open_webui.models.functions import Functions

        f = await Functions.get_function_by_id(self._id)
        if not f or not f.is_active:
            return None
        return self.Valves(**{k: v for k, v in (await Functions.get_function_valves_by_id(self._id) or {}).items() if v is not None})

    async def _report(self, text: str) -> None:
        from open_webui.models.functions import Functions

        v = await Functions.get_function_valves_by_id(self._id) or {}
        if v.get("status") != text:
            await Functions.update_function_valves_by_id(self._id, {**v, "status": text})
