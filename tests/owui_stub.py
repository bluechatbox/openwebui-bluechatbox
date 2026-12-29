"""A small stand-in for Open WebUI's web API, for trying the plugin against the real BlueChatBox without a full install.

Run: python tests/owui_stub.py   (its state goes to $DATA_DIR; the model just repeats what you say)
"""
import asyncio, json, os, sys, time, uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
CHATS, FILES, RUNS = {}, {}, {}


def words(q):
    said = q["messages"][-1]["content"]; m = q.get("user_message") or {}
    pics = sum(1 for f in m.get("files") or [] if f["type"] == "image"); docs = [FILES[f["id"]][2][:80].decode(errors="replace") for f in m.get("files") or [] if f["type"] != "image"]
    if "story" in said: return " ".join(f"word{i}" for i in range(400))
    return f"**{q['model']}** heard: {said}" + (f" ({pics} photo)" if pics else "") + (f" (file says: {docs[0]})" if docs else "")


async def write(cid, mid, q):
    msg = CHATS[cid]["chat"]["history"]["messages"][mid]
    try:
        if "tool" in q["messages"][-1]["content"]:
            call = {"type": "function_call", "id": "c1", "call_id": "c1", "name": "turn_on_lights", "arguments": json.dumps({"room": "kitchen"}), "status": "pending"}
            msg["output"] = [call]; ev = RUNS.setdefault("ok:" + mid, asyncio.Event()); await ev.wait()
            msg["output"] = [*msg["output"], {"type": "function_call_output", "call_id": "c1"}]
            text = "The lights are on." if call["status"] == "approved" else "OK, I left them off."
        else: text = words(q)
        for w in text.split(" "): msg["content"] += w + " "; await asyncio.sleep(0.08)
        if "draw" in q["messages"][-1]["content"]: msg["content"] += "\n\n![pic](data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==)"
    finally: msg["done"] = True; RUNS.pop(cid, None)


async def route(method, path, body, raw, ctype):
    p = path.strip("/").split("/")
    if path == "/api/v1/users/user/settings": return {"ui": {}}
    if path == "/api/config": return {"default_models": "echo"}
    if path == "/api/models": return {"data": [{"id": "echo", "name": "Echo"}, {"id": "parrot", "name": "Parrot"}]}
    if path == "/api/v1/audio/transcriptions": return {"text": "words from the voice note"}
    if path == "/api/v1/files/":
        head, _, rest = raw.partition(b"\r\n\r\n"); i = str(uuid.uuid4()); FILES[i] = ("f", "", rest.rsplit(b"\r\n--", 1)[0]); return {"id": i, "meta": {}}
    if path == "/api/v1/chats/new": i = str(uuid.uuid4()); CHATS[i] = {"id": i, "title": body["chat"]["title"], "chat": body["chat"]}; print("CHAT", body["chat"]["title"], flush=True); return CHATS[i]
    if path == "/api/chat/completions":
        if "id" not in body: return {"choices": [{"message": {"content": "guest answer, tools: " + str(body.get("tools"))}}]}
        cid = body.get("chat_id") or str(uuid.uuid4()); c = CHATS.setdefault(cid, {"id": cid, "title": "Chat", "chat": {"history": {"messages": {}}}}); h = c["chat"]["history"]
        h["messages"][body["user_message"]["id"]] = body["user_message"]; h["messages"][body["id"]] = {"id": body["id"], "role": "assistant", "content": "", "done": False}; h["currentId"] = body["id"]
        RUNS[cid] = asyncio.create_task(write(cid, body["id"], body)); return {"status": True, "chat_id": cid}
    if p[:3] == ["api", "v1", "chats"]:
        c = CHATS.get(p[3])
        if not c: return None
        if p[-1] == "cancel" and p[3] in RUNS: RUNS[p[3]].cancel(); return {}
        if p[-1] == "resolve":
            m = c["chat"]["history"]["messages"][p[5]]; m["output"][0]["status"] = "approved" if body["action"] == "approve" else "rejected"; m["output"][0]["approved"] = body["action"] == "approve"; RUNS["ok:" + p[5]].set(); return {}
        if len(p) == 6: c["chat"]["history"]["messages"][p[5]]["content"] = body["content"]; return c
        return {**c, "run_ids": ["r"] if p[3] in RUNS else []}
    return None


async def app(scope, receive, send):
    raw = b""
    while True:
        m = await receive(); raw += m.get("body", b"")
        if not m.get("more_body"): break
    h = {k.decode().lower(): v.decode() for k, v in scope["headers"]}; body = json.loads(raw) if raw and "json" in h.get("content-type", "") else {}
    r = await route(scope["method"], scope["path"], body, raw, h.get("content-type", "")); b = json.dumps(r if r is not None else {"detail": "not found"}).encode()
    await send({"type": "http.response.start", "status": 200 if r is not None else 404, "headers": [(b"content-type", b"application/json")]}); await send({"type": "http.response.body", "body": b})


async def main():
    import logging
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s"); logging.getLogger("httpx").setLevel(logging.WARNING)
    from open_webui_bluechatbox.service import Service, Settings
    async def report(t): print("STATUS", t, flush=True)
    s = Service(app, Settings(api_key="stub", agent_name=os.environ.get("AGENT_NAME", "Open WebUI Test")), report); s.start(); await asyncio.Event().wait()

if __name__ == "__main__": asyncio.run(main())
