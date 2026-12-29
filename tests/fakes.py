"""A pretend BlueChatBox (port 9100) and a pretend model provider (port 9101) for live_sim.py."""
import asyncio, base64, json, re, sys, time, uuid
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

b = FastAPI(); S = {"claimed": False, "msgs": [], "sent": {}, "events": [], "evid": 0, "calls": [], "files": {}, "removed": False, "signups": 0, "down": False}
OWNER = {"user_id": "owner", "name": "Koala", "username": "koala"}
chats = {"main": {"chat_id": "main", "is_main": True}, "side": {"chat_id": "side", "is_main": False, "title": ""}}

@b.post("/agent/identity")
async def ident(r: Request):
    S["signups"] += 1; S["removed"] = False; S["claimed"] = False
    return {"agent_id": f"agent{S['signups']}", "name": (await r.json())["name"], "credentials": {"access_token": "t", "refresh_token": "r", "expires_in": 3600},
            "claim": {"code": "ABC-123", "claim_uri": "http://bcb.test/claim/xyz"}}
@b.post("/agent/token")
async def tok():
    if S["removed"]: return JSONResponse({"error": "agent_removed"}, 400)
    return {"access_token": "t", "refresh_token": "r", "expires_in": 3600}
@b.get("/f/{fid}")
async def fget(fid: str): d = S["files"][fid]; return Response(d[1], media_type=d[0])
@b.post("/mcp")
async def mcp(r: Request):
    q = await r.json(); n, a = q["params"]["name"], q["params"]["arguments"]
    if S["down"]: return JSONResponse({}, 503)
    if S["removed"]: return {"jsonrpc": "2.0", "id": q["id"], "result": {"isError": True, "content": [{"type": "text", "text": "agent_removed: gone"}]}}
    if n != "wait_for_messages": S["calls"].append([n, {k: (v if k != "data_base64" else len(v)) for k, v in a.items()}, time.time()])
    out = {}
    if n == "whoami": out = {"user_id": "agent", "name": "Open WebUI", "username": "owui", "claimed": S["claimed"], "owner": OWNER if S["claimed"] else None,
                             "features": {"side_chats": True, "long_tasks": True, "command_list": True}}
    elif n == "open_owner_dm":
        out = {"chat_id": "main"}
        if S.get("eager"): S["msgs"].append({"id": "early", "seq": 1, "chat_id": "main", "sender": OWNER, "content": "even before the hello"})
    elif n == "list_owner_chats": out = {"side_chats_enabled": True, "new_chats": "ask", "chats": list(chats.values())}
    elif n == "e2e": out = {"available": False}
    elif n in ("send_message", "send_file"):
        mid = f"a{len(S['sent']) + 1}"; S["sent"][mid] = {"id": mid, "at": time.time(), "edits": 0, **a}; out = {"message": {"id": mid, "seq": len(S["msgs"])}}
        if S.get("eager") and "I'm your" in a.get("content", ""): S["eager"] = False; S["msgs"].append({"id": "eager", "seq": len(S["msgs"]) + 1, "chat_id": "main", "sender": OWNER, "content": "quick first question"})
    elif n == "edit_message": S["sent"][a["message_id"]].update(edits=S["sent"][a["message_id"]]["edits"] + 1, **a); out = {"edited": True}
    elif n == "delete_message": S["sent"].pop(a["message_id"], None)
    elif n == "read_messages": out = {"messages": [{**m, "author": "Koala", "author_user_id": m["sender"]["user_id"], "from_owner": m["sender"]["user_id"] == "owner"} for m in S["msgs"] if m["chat_id"] == a["chat_id"]]}
    elif n == "new_chat":
        cid = f"new{len(chats)}"; chats[cid] = {"chat_id": cid, "is_main": False, "title": a["title"]}; out = {"chat_id": cid}
    elif n == "create_poll": out = {"message": {"id": "poll1"}}
    elif n == "search_messages": out = {"results": [{"message_id": "m7", "content": "the needle", "author": "Koala"}]}
    elif n == "ask_owner": S["rq"] = S.get("rq", 0) + 1; out = {"decision": S.get("decision", "pending"), "request_id": f"rq{S['rq']}", "reason": S.get("reason", "")}
    elif n == "wait_for_messages":
        end = time.time() + min(4, a.get("timeout_seconds", 4)); cur = a.get("after_seq_by_chat") or {}
        while True:
            ms = [m for m in S["msgs"] if m["seq"] > int(cur.get(m["chat_id"], 0))]; ev = [e for e in S["events"] if e["n"] > a.get("chat_events_after", 0)]
            if ms or ev or time.time() > end: break
            await asyncio.sleep(0.05)
        out = {"messages": ms, "chat_events": ev, "chat_events_after": S["evid"]}
    return {"jsonrpc": "2.0", "id": q["id"], "result": {"structuredContent": out}}
@b.post("/ctl/say")
async def say(r: Request):
    a = await r.json(); u = a.pop("user", None)
    m = {"id": str(uuid.uuid4()), "seq": len(S["msgs"]) + 1, "chat_id": "main", "sender": u or OWNER, **a}
    if m["chat_id"].startswith("g"): m["chat_kind"] = "group"
    S["msgs"].append(m); return m
@b.post("/ctl/event")
async def ev(r: Request): S["evid"] += 1; S["events"].append({"n": S["evid"], **await r.json()}); return {}
@b.post("/ctl/set")
async def st(r: Request): S.update(await r.json()); return {}
@b.post("/ctl/file")
async def fput(r: Request): a = await r.json(); i = uuid.uuid4().hex; S["files"][i] = (a["mime"], base64.b64decode(a["data"])); return {"id": i}
@b.get("/ctl/state")
async def state(): return {k: v for k, v in S.items() if k != "files"}

# -- the model ------------------------------------------------------------------------------------------
m = FastAPI(); seen = []
def chunk(d, fin=None): return "data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "model": "toy", "choices": [{"index": 0, "delta": d, "finish_reason": fin}]}) + "\n\n"
def txt(c): return c if isinstance(c, str) else " ".join(p.get("text", "") for p in c if p.get("type") == "text") + "".join(" <image>" for p in c if p.get("type") == "image_url")
@m.get("/v1/models")
async def models(): return {"object": "list", "data": [{"id": "toy", "object": "model", "owned_by": "me"}, {"id": "other-model", "object": "model", "owned_by": "me"}]}
@m.get("/seen")
async def sn(): return seen
@m.post("/v1/audio/transcriptions")
async def stt(): return {"text": "words from the voice note"}
SOUND = {}
@m.post("/v1/audio/speech")
async def tts(r: Request): SOUND.setdefault("said", []).append((await r.json())["input"]); return Response(open(sys.argv[1], "rb").read(), media_type="audio/mpeg")
@m.get("/said")
async def said(): return SOUND.get("said", [])
@m.post("/v1/chat/completions")
async def comp(r: Request):
    q = await r.json(); seen.append(q); ms = q["messages"]; last = txt([x for x in ms if x["role"] == "user"][-1]["content"]); n = len([x for x in ms if x["role"] == "user"])
    if "concise, 3-5 word title" in last or "title" in last and "chat_history" in last: return title(q)
    tool = ms[-1]["role"] == "tool"
    if "fail please" in last: return JSONResponse({"error": {"message": "the model fell over"}}, 500)
    t = f"[{q['model']}] You said: {last} (message no. {n})"
    if "think first" in last: t = "<think>secret thoughts</think>" + t
    if "draw" in last: t += " ![pic](data:image/png;base64," + PNG + ")"
    if "long story" in last: t = " ".join(f"word{i}" for i in range(400))
    if "very long text" in last: t = "\n\n".join(f"Paragraph {i}: " + "lorem ipsum dolor " * 12 for i in range(45))
    if tool: t = "Tool said: " + txt(ms[-1]["content"])[:400]
    if tool and "[SILENT]" in t and "quietly" in last: t = "[SILENT]"
    can = [x["function"]["name"] for x in q.get("tools") or []]
    if "please look it up" in last and not tool and "ask_owner" in can and not q.get("stream"):
        return {"id": "x", "object": "chat.completion", "model": q["model"], "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [{"id": "o1", "type": "function", "function": {"name": "ask_owner", "arguments": json.dumps({"request": "look up the secret number"})}}]}, "finish_reason": "tool_calls"}]}
    if not q.get("stream"): return {"id": "x", "object": "chat.completion", "model": q["model"], "choices": [{"index": 0, "message": {"role": "assistant", "content": t}, "finish_reason": "stop"}]}
    async def g():
        names = [x["function"]["name"] for x in q.get("tools") or []]
        if not tool and "use the tool" in last and "ask_owner" in names:
            yield chunk({"tool_calls": [{"index": 0, "id": "o" + uuid.uuid4().hex[:8], "type": "function", "function": {"name": "ask_owner", "arguments": json.dumps({"request": "get the secret number"})}}]}); yield chunk({}, "tool_calls"); yield "data: [DONE]\n\n"; return
        if not tool and ("use the tool" in last or "What it needs" in last or "slow tool" in last) and names:
            yield chunk({"content": "Let me check. "}); await asyncio.sleep(0.3)
            yield chunk({"tool_calls": [{"index": 0, "id": "c" + uuid.uuid4().hex[:8], "type": "function", "function": {"name": "secret_number", "arguments": json.dumps({"why": "slow" if "slow tool" in last else "asked"})}}]}); yield chunk({}, "tool_calls"); yield "data: [DONE]\n\n"; return
        if tool and "What it needs" in last and "check with the owner" in last and "4711" in txt(ms[-1]["content"]):
            yield chunk({"tool_calls": [{"index": 0, "id": "s" + uuid.uuid4().hex[:8], "type": "function", "function": {"name": "ask_user", "arguments": json.dumps({"questions": [{"id": "share", "header": "Share", "question": "Post the number in the group?", "options": [{"label": "Post it", "description": "all see it"}, {"label": "Keep it", "description": "nobody does"}]}]})}}]}); yield chunk({}, "tool_calls"); yield "data: [DONE]\n\n"; return
        call = re.search(r"call:(\w+) (\{.*\})", last, re.S)
        if not tool and call:
            yield chunk({"tool_calls": [{"index": 0, "id": "k" + uuid.uuid4().hex[:8], "type": "function", "function": {"name": call.group(1), "arguments": call.group(2)}}]}); yield chunk({}, "tool_calls"); yield "data: [DONE]\n\n"; return
        if not tool and "read it" in last and "view_file" in names:  # as a real model does with an attached file
            fid = re.search(r'id="([0-9a-f-]{36})"', last).group(1)
            yield chunk({"tool_calls": [{"index": 0, "id": "f" + uuid.uuid4().hex[:8], "type": "function", "function": {"name": "view_file", "arguments": json.dumps({"file_id": fid})}}]}); yield chunk({}, "tool_calls"); yield "data: [DONE]\n\n"; return
        if not tool and "ask me something" in last:
            arg = {"questions": [{"id": "color", "header": "Color", "question": "Which color?", "options": [{"label": "Red", "description": "warm"}, {"label": "Blue", "description": "cool"}]}]}
            yield chunk({"tool_calls": [{"index": 0, "id": "q" + uuid.uuid4().hex[:8], "type": "function", "function": {"name": "ask_user", "arguments": json.dumps(arg)}}]}); yield chunk({}, "tool_calls"); yield "data: [DONE]\n\n"; return
        slow = 0.1 if "long story" in last else 0.002 if "very long" in last else 0.05
        for w in t.split(" "): yield chunk({"content": w + " "}); await asyncio.sleep(slow)
        yield chunk({}, "stop"); yield "data: [DONE]\n\n"
    return StreamingResponse(g(), media_type="text/event-stream")
def title(q):
    o = {"id": "x", "object": "chat.completion", "model": q["model"], "choices": [{"index": 0, "message": {"role": "assistant", "content": '{"title": "A nice title"}'}, "finish_reason": "stop"}]}
    return o
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="

async def main():
    await asyncio.gather(*(uvicorn.Server(uvicorn.Config(a, port=p, log_level="warning")).serve() for a, p in ((b, 9100), (m, 9101))))
if __name__ == "__main__": asyncio.run(main())
