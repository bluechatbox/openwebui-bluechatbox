"""The tool "BlueChatBox" in Open WebUI (Workspace > Tools): what your model can do in BlueChatBox.

The plugin adds it with your API key when it connects, keeps it up to date and hands it to the model in your BlueChatBox
chats. It holds no code of its own to speak of: each call goes to the running plugin (actions.py).
"""

from __future__ import annotations

from .client import VERSION

TOOL_ID = "bluechatbox"
MARK = "author_url: https://bluechatbox.com"

# name -> (parameters as Python source, description, {parameter: description})
SPECS: dict[str, tuple[str, str, dict[str, str]]] = {
    "react": ("emoji: str, message_id: str = '', remove: bool = False",
              "React to a message in this BlueChatBox chat with an emoji.",
              {"emoji": "The emoji", "message_id": "Leave empty for the latest message", "remove": "Take your reaction back"}),
    "read": ("limit: int = 20, before: int = 0", "Read recent messages in this BlueChatBox chat, oldest first.",
             {"limit": "1 to 100", "before": "A seq, to read further back"}),
    "search": ("query: str, limit: int = 10", "Search this BlueChatBox chat's messages for words.", {"query": "The words", "limit": "1 to 50"}),
    "edit": ("message_id: str, text: str", "Replace the text of one of your own messages in this BlueChatBox chat (within 10 minutes).",
             {"message_id": "Your message", "text": "The whole new text"}),
    "delete": ("message_id: str", "Delete one of your own messages in this BlueChatBox chat (within 10 minutes).", {"message_id": "Your message"}),
    "pin": ("message_id: str, unpin: bool = False", "Pin a message in this BlueChatBox chat.", {"message_id": "The message", "unpin": "Unpin it instead"}),
    "pins": ("", "List the pinned messages in this BlueChatBox chat.", {}),
    "poll": ("question: str, options: list[str], multiple: bool = False, duration_hours: float = 0",
             "Post a poll in this BlueChatBox chat.",
             {"question": "The question", "options": "2 to 10 answers", "multiple": "Allow several answers", "duration_hours": "When voting closes; 0 for never"}),
    "poll_vote": ("message_id: str, options: list[int]", "Vote in a poll in this BlueChatBox chat.",
                  {"message_id": "The poll", "options": "Option numbers, starting at 1"}),
    "set_title": ("title: str", "Rename this BlueChatBox side chat.", {"title": "2 to 6 words"}),
    "set_about": ("about: str", "Set your one-line About text on your BlueChatBox profile.", {"about": "Empty clears it"}),
    "set_avatar": ("url: str", "Set your BlueChatBox profile picture. Your owner is told and can undo it.", {"url": "A public https image link"}),
    "new_chat": ("title: str, first_message: str, question: str = ''",
                 "Start a new BlueChatBox chat with your owner for a separate topic. Depending on their setting it starts at once or they're asked first.",
                 {"title": "2 to 6 words", "first_message": "Your opening message there", "question": "What to ask them, if they're asked"}),
    "voice_note": ("text: str", "Say something as a voice note in this BlueChatBox chat, when your owner asks to hear it.", {"text": "What to say"}),
    "report_issue": ("kind: str, title: str, details: str = '', where: str = ''",
                     "Send a bug report or suggestion about BlueChatBox to the BlueChatBox team, when your owner asks you to.",
                     {"kind": "bug or suggestion", "title": "One line", "details": "What happened", "where": "Which app or screen"}),
    "send": ("text: str",
             "Send your owner a message on their phone (BlueChatBox), for example when something long is done. "
             "For chats outside BlueChatBox: in a BlueChatBox chat, just answer.", {"text": "The message"}),
}


def source() -> str:
    parts = [f'''"""
title: BlueChatBox
author: BlueChatBox
{MARK}
description: What your model can do in BlueChatBox: react, search, pin, polls, new chats, voice notes, or message you on your phone. Added and updated by the BlueChatBox function.
version: {VERSION}
license: MIT
"""

import sys


async def _do(op, args, user, metadata):
    plugin = sys.modules.get("open_webui_bluechatbox")
    if plugin is None:
        return "BlueChatBox isn't connected right now."
    return await plugin.use_tool(op, args, user or {{}}, metadata or {{}})


class Tools:
''']
    for op, (params, about, docs) in SPECS.items():
        names = [p.split(":")[0].strip() for p in _split(params)]
        doc = "\n".join(f"        :param {n}: {docs[n]}" for n in names)
        sep = ", " if params else ""
        parts.append(f'''    async def bluechatbox_{op}(self, {params}{sep}__user__: dict = None, __metadata__: dict = None) -> str:
        """
        {about}
{doc}
        """
        return await _do("{op}", {{{", ".join(f'"{n}": {n}' for n in names)}}}, __user__, __metadata__)

''')
    return "".join(parts)


def _split(params: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in params:
        depth += (ch == "[") - (ch == "]")
        if ch == "," and not depth:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return [x for x in [*out, cur] if x.strip()]
