"""The function in a real Open WebUI, with a pretend BlueChatBox and a pretend model (fakes.py).

Run: python tests/live_sim.py   (needs open-webui and this package installed; takes a few minutes)
"""
import base64, json, os, re, subprocess, sys, tempfile, time, uuid
from pathlib import Path
import httpx

HERE = Path(__file__).resolve().parent; TMP = tempfile.mkdtemp(); n = 0
ENV = {**os.environ, "DATA_DIR": TMP, "WEBUI_SECRET_KEY": "test-only-" + "x" * 40, "HF_HUB_OFFLINE": "1", "ENABLE_OLLAMA_API": "false", "ENABLE_API_KEYS": os.environ.get("KEYS", "false"),
       "OPENAI_API_BASE_URL": "http://127.0.0.1:9101/v1", "OPENAI_API_KEY": "x", "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
       "BLUECHATBOX_BASE_URL": "http://127.0.0.1:9100", "AUDIO_STT_ENGINE": "openai", "AUDIO_STT_OPENAI_API_BASE_URL": "http://127.0.0.1:9101/v1", "AUDIO_STT_OPENAI_API_KEY": "x", "AUDIO_STT_MODEL": "whisper", "AUDIO_TTS_OPENAI_API_BASE_URL": "http://127.0.0.1:9101/v1", "AUDIO_TTS_OPENAI_API_KEY": "x", "RAG_EMBEDDING_ENGINE": "openai",
       "ENABLE_TOOL_PERMISSIONS": "true", "BYPASS_EMBEDDING_AND_RETRIEVAL": "true"}
f = httpx.Client(base_url="http://127.0.0.1:9100", timeout=30, trust_env=False); mod = httpx.Client(base_url="http://127.0.0.1:9101", timeout=30, trust_env=False)
c = httpx.Client(base_url="http://127.0.0.1:9200", timeout=120, trust_env=False)
LOG = open(os.environ.get("LIVE_LOG") or f"{TMP}/server.log", "a")

def ok(cond, label, more=""):
    global n
    if not cond: print("FAIL:", label, str(more)[:1500]); raise SystemExit(1)
    n += 1; print("ok:", label)
def until(fn, secs=30, step=0.1):
    end = time.time() + secs
    while time.time() < end:
        try: r = fn()
        except httpx.HTTPError: r = None
        if r: return r
        time.sleep(step)
    return None
def st(): return f.get("/ctl/state").json()
def sent(): return list(st()["sent"].values())
def calls(name): return [x[1] for x in st()["calls"] if x[0] == name]
def say(text, **kw): return f.post("/ctl/say", json={"content": text, **kw}).json()
def after(k, chat="main", pred=lambda x: True, secs=30):
    """The first finished message in a chat after the first k."""
    return until(lambda: next((x for x in sent()[k:] if x["chat_id"] == chat and (not x.get("streaming") or x.get("streaming_done")) and pred(x)), None), secs)
def ask(text, chat="main", pred=lambda x: True, secs=30, **kw):
    k = len(sent()); say(text, chat_id=chat, **kw); return after(k, chat, pred, secs)
def up():
    p = subprocess.Popen([sys.executable, str(HERE / "serve_openwebui.py")], env=ENV, stdout=LOG, stderr=LOG, cwd=TMP)
    if not until(lambda: c.get("/health").status_code == 200, 180, 1): raise SystemExit("Open WebUI didn't start")
    return p
def down(p): p.terminate(); p.wait(60)  # on Windows this is a hard kill, as when the computer is switched off
def valves(**kw):
    v = {k: x for k, x in (c.get("/api/v1/functions/id/bluechatbox/valves").json() or {}).items() if x is not None}
    r = c.post("/api/v1/functions/id/bluechatbox/valves/update", json={**v, **kw}); assert r.status_code == 200, r.text
def status(): return (c.get("/api/v1/functions/id/bluechatbox/valves").json() or {}).get("status") or ""
def mychats(): return c.get("/api/v1/chats/").json()
def filed(name, mime, data):
    i = f.post("/ctl/file", json={"mime": mime, "data": base64.b64encode(data).decode()}).json()["id"]
    return f"![image](http://127.0.0.1:9100/f/{i})" if mime.startswith("image/") else f"[file:{name}|{len(data)}|{mime}](http://127.0.0.1:9100/f/{i})"

def recording():
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=duration=2", f"{TMP}/v.m4a"], check=True); return Path(f"{TMP}/v.m4a").read_bytes()

subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=duration=3", f"{TMP}/s.mp3"], check=True)
fakes = subprocess.Popen([sys.executable, str(HERE / "fakes.py"), f"{TMP}/s.mp3"], stdout=LOG, stderr=LOG); srv = None
try:
    until(lambda: f.get("/ctl/state").status_code == 200); srv = up()
    r = c.post("/api/v1/auths/signup", json={"name": "Tony", "email": "tony@test.local", "password": "test-pass-1234"}).json(); c.headers["Authorization"] = "Bearer " + r["token"]
    code = (HERE.parent / "function" / "bluechatbox.py").read_text()
    r = c.post("/api/v1/functions/create", json={"id": "bluechatbox", "name": "BlueChatBox", "content": code, "meta": {"description": "x"}}); ok(r.status_code == 200 and r.json()["type"] == "event", "Open WebUI takes the function", r.text)
    spec = c.get("/api/v1/functions/id/bluechatbox/valves/spec").json(); ok("api_key" in spec["properties"], "its settings show")
    ok(c.post("/api/v1/functions/id/bluechatbox/toggle").json()["is_active"], "it switches on")
    if ENV["ENABLE_API_KEYS"] == "true":  # with a key, as in 0.1
        valves(api_key=c.post("/api/v1/auths/api_key").json()["api_key"])
    else: ok(c.post("/api/v1/auths/api_key").status_code == 403, "(API keys are off, as they are by default)")
    ok(until(lambda: "claim/xyz" in status() and "ABC-123" in status()), "no key needed: the link and the code show in the settings", status())
    valves(api_key="sk-wrong"); ok(until(lambda: "refused this API key" in status()), "a wrong key is named as such", status())
    valves(api_key="" if ENV["ENABLE_API_KEYS"] != "true" else c.post("/api/v1/auths/api_key").json()["api_key"]); ok(until(lambda: "claim/xyz" in status()), "...and without it the link is back", status())
    ch = until(lambda: next((x for x in mychats() if x["title"] == "Connect BlueChatBox"), None)); ok(ch, "...and as a chat in the sidebar")
    note = lambda: list(c.get(f"/api/v1/chats/{ch['id']}").json()["chat"]["history"]["messages"].values())[0]["content"]
    ok("claim/xyz" in note() and "ABC-123" in note() and "(Tony)" in note(), "...with the link in it, and whose account it is", note()); ok(st()["signups"] == 1, "one account was made")
    f.post("/ctl/set", json={"claimed": True, "eager": True}); ok(after(0, pred=lambda x: "I'm your Open WebUI" in x["content"]), "approved: it says hello in BlueChatBox")
    ok(until(lambda: "Connected to Koala" in status()), "...the settings say so", status()); ok(until(lambda: "@koala" in note() and "claim/xyz" not in note()), "...and the chat says who approved it", note())
    ok(until(lambda: calls("set_capabilities")) and calls("set_capabilities")[0]["plugin"] == "open-webui-bluechatbox", "BlueChatBox knows what the plugin can do")
    ok(until(lambda: calls("report_commands")) and [x["name"] for x in calls("report_commands")[0]["commands"]][:2] == ["new", "model"], "the \"/\" list is sent")

    ok(after(0, pred=lambda x: "quick first question" in x["content"]), "a question sent right after the hello is answered"); ok(after(0, pred=lambda x: "even before the hello" in x["content"]), "...and one sent before it"); say("/new"); time.sleep(1)

    # conversation
    x = ask("hello there"); ok(x and "You said: hello there (message no. 1)" in x["content"], "a message is answered", x)
    x = ask("again"); ok(x and "(message no. 2)" in x["content"], "the conversation is remembered", x)
    x = ask("in the side chat", chat="side", side_chat=True); ok(x and "(message no. 1)" in x["content"], "a side chat is its own conversation", x)
    ok(until(lambda: calls("set_chat_title")), "...and gets a title from its first words"); ok(until(lambda: len([t for t in mychats() if "nice title" in t["title"].lower()]) == 3), "both are in Open WebUI, titled by Open WebUI", mychats())
    k = len(sent()); say("tell me a long story"); mid = until(lambda: next((x for x in sent()[k:] if x.get("streaming") and x["edits"] >= 2), None)); ok(mid, "an answer shows while it's being written", sent()[k:])
    card = until(lambda: next((x for x in sent()[k:] if x.get("task")), None), 15); ok(card and card["task"]["status"] == "running", "a long one gets a task card")
    f.post("/ctl/event", json={"type": "task.stop", "message_id": card["id"], "task_id": card["task"]["id"]})
    ok(until(lambda: st()["sent"][card["id"]]["task"]["status"] == "stopped"), "...whose Stop button works"); ok(until(lambda: st()["sent"][mid["id"]].get("streaming_done")), "...the half answer stays, marked as finished")
    ok("word399" not in st()["sent"][mid["id"]]["content"], "...and the model really stopped"); x = ask("still ok?"); ok(x and "still ok?" in x["content"], "the next message is answered as usual", x)
    k = len(sent()); say("tell me a long story"); until(lambda: any(x.get("streaming") for x in sent()[k:])); say("/stop"); ok(after(k, pred=lambda x: x["content"] == "Stopped."), "/stop works too")
    k = len(sent()); say("one"); say("two"); say("three"); ok(after(k, pred=lambda x: "three (" in x["content"]) and re.findall(r"\b(one|two|three)\b", " ".join(x["content"] for x in sent()[k:])) == ["one", "two", "three"], "messages sent quickly are answered in order", sent()[k:])
    k = len(sent()); say("a very long text please"); after(k, pred=lambda x: "Paragraph 44:" in x["content"], secs=60); parts = [x for x in sent()[k:] if x["content"].startswith("Paragraph")]
    ok(len(parts) >= 2 and all(len(x["content"]) <= 3900 for x in parts) and all(any(f"Paragraph {i}:" in x["content"] for x in parts) for i in range(45)), "a long answer continues in more messages, nothing lost", [len(x["content"]) for x in parts])
    x = ask("think first"); ok(x and "secret thoughts" not in x["content"] and "You said" in x["content"], "the model's thinking isn't posted", x)
    x = ask("fail please"); ok(x and "couldn't" in x["content"] and "fell over" in x["content"], "a model's error is passed on in plain words", x)
    x = ask("say it again", reply_to=sent()[1]["id"]); ok(x, "a reply to an earlier message works")

    # files and voice
    x = ask("what's this? " + filed("a.png", "image/png", base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="))); ok(x and "<image>" in x["content"], "a photo reaches the model", x)
    x = ask("read it " + filed("notes.txt", "text/plain", b"The password of the day is PINEAPPLE.")); ok(x and "PINEAPPLE" in x["content"], "a file's contents reach the model", (x, [y["function"]["name"] for y in mod.get("/seen").json()[-1].get("tools") or []]))
    x = ask(filed("v.m4a", "audio/mp4", recording())); ok(x and "words from the voice note" in x["content"], "a voice note is written out and answered", x)
    k = len(sent()); say("draw something"); x = until(lambda: next((x for x in sent()[k:] if x.get("filename")), None)); ok(x and x["mime_type"] == "image/png", "a picture in an answer is sent as a picture", sent()[k:]); ok(not any("data:image" in x.get("content", "") for x in sent()[k:]), "...not as text")

    # tools, with and without asking
    tool = 'class Tools:\n    def secret_number(self, why: str) -> str:\n        """Get the secret number.\n        :param why: reason"""\n        import time\n        time.sleep(6 if why == "slow" else 0)\n        return "the number is 4711"\n'
    r = c.post("/api/v1/tools/create", json={"id": "numbers", "name": "Numbers", "content": tool, "meta": {"description": "x"}}); ok(r.status_code == 200, "(a test tool)", r.text)
    r = c.post("/api/v1/models/create", json={"id": "helper", "name": "Helper", "base_model_id": "toy", "params": {}, "meta": {"toolIds": ["numbers"]}}); ok(r.status_code == 200, "(a model with that tool)", r.text)
    x = ask("/model"); ok(x and "Helper" in x["content"] and any(b["reply"] == "/model helper" for b in x["buttons"]), "/model lists the models, with buttons", x)
    x = ask("/model helper"); ok(x and "now uses Helper" in x["content"], "/model changes it", x)
    x = ask("use the tool", pred=lambda x: "Tool said" in x["content"]); ok(x and "4711" in x["content"] and "Let me check." in x["content"], "a model's tools work from BlueChatBox", sent()[-3:])
    ui = c.get("/api/v1/users/user/settings").json() or {}; r = c.post("/api/v1/users/user/settings/update", json={"ui": {**(ui.get("ui") or {}), "params": {"tool_approval_mode": "ask"}}}); ok(r.status_code == 200, "(tools now need an OK)", r.text)
    k = len(sent()); say("use the tool again"); q = until(lambda: next((x for x in sent()[k:] if x.get("buttons")), None)); ok(q and "May I use secret number?" in q["content"] and [b["label"] for b in q["buttons"]] == ["Allow", "Don't allow"], "a tool that needs an OK asks with buttons", sent()[k:])
    ok(not any("4711" in x["content"] for x in sent()[k:]), "...and waits"); say("Allow", answered_button=q["id"], button_index=0); ok(after(k, pred=lambda x: "4711" in x["content"]), "Allow: the tool runs and the answer goes on", sent()[k:])
    k = len(sent()); say("use the tool again"); q = until(lambda: next((x for x in sent()[k:] if x.get("buttons")), None)); say("Don't allow", answered_button=q["id"], button_index=1)
    x = after(k, pred=lambda x: "Tool said" in x["content"]); ok(x and "4711" not in x["content"] and "reject" in x["content"], "Don't allow: the tool doesn't run", x)
    k = len(sent()); say("use the tool again"); q = until(lambda: next((x for x in sent()[k:] if x.get("buttons")), None)); say("Allow", user={"user_id": "stranger", "name": "S"}); time.sleep(2); ok(not any("4711" in x["content"] for x in sent()[k:]), "nobody else can allow it")
    say("/stop"); ok(after(k, pred=lambda x: x["content"] == "Stopped."), "/stop ends the wait"); x = ask("fine?"); ok(x and "fine?" in x["content"], "...and the chat goes on", x)
    k = len(sent()); say("ask me something"); q = until(lambda: next((x for x in sent()[k:] if x.get("buttons")), None)); ok(q and "Which color?" in q["content"] and [b["label"] for b in q["buttons"]] == ["Red", "Blue"], "the model's own questions come with buttons", sent()[k:])
    say("Blue", answered_button=q["id"], button_index=1); x = after(k, pred=lambda x: "Tool said" in x["content"]); ok(x and "Blue" in x["content"], "...and the model gets the answer", x)
    x = ask("/status"); ok(x and "Model: Helper" in x["content"], "/status", x); x = ask("/new"); x = ask("fresh"); ok(x and "(message no. 1)" in x["content"], "/new starts fresh", x)

    # groups
    P = {"user_id": "anna", "name": "Anna", "username": "anna"}
    k = len(sent()); say("just chatting", chat_id="g1", user=P); time.sleep(2); ok(len(sent()) == k, "in a group it stays quiet unless addressed")
    x = ask("@owui what's up, use the tool", chat="g1", user=P); ok(x and "You said" in x["content"], "someone who mentions it is answered", x)
    q = next(y for y in reversed(mod.get("/seen").json()) if "Anna" in json.dumps(y["messages"])); ok([y["function"]["name"] for y in q["tools"]] == ["ask_owner"] and "just chatting" in json.dumps(q["messages"]), "...without any of the owner's tools, knowing what was said before", q); ok(q["model"] == "toy", "...from the plain model"); ok("With your owner's OK" in q["messages"][0]["content"], "...which knows what could be done with the owner's OK", q["messages"][0])
    ok(not any("Anna" in t["title"] for t in mychats()) and "fresh" not in json.dumps(q["messages"]), "...and nothing of the owner's chats")
    k = len(sent()); say("/model other-model", chat_id="g1", user=P); time.sleep(2); ok(len(sent()) == k, "others can't use the commands")
    x = ask("@owui hello from me", chat="g1"); ok(x and "hello from me" in x["content"], "the owner is answered there too", x)
    k = len(sent()); say("hi there", user=P); time.sleep(2); ok(len(sent()) == k, "a stranger in the owner's own chat is ignored")

    ok("hello from me" in x["content"], "(the owner's group chat works)")
    k = len(sent()); say("/model helper", chat_id="g1"); after(k, "g1")
    card = lambda n: until(lambda: len(calls("ask_owner")) > n and calls("ask_owner")[-1]); decide = lambda d: f.post("/ctl/event", json={"type": "action." + ("expired" if d == "expired" else "decided"), "request_id": f"rq{st()['rq']}", "decision": d})
    numbers = lambda k: [x for x in sent()[k:] if "4711" in x.get("content", "")]
    k, n0 = len(sent()), len(calls("ask_owner")); say("@owui use the tool", chat_id="g1"); r = card(n0)
    ok(r and r["confirm"] and r["requester_id"] == "owner" and r["details"] == 'secret_number {"why": "asked"}', "in a group, the owner's own request gets a card with the exact call", r); time.sleep(2); ok(not numbers(k), "...and nothing runs before")
    decide("allowed"); ok(after(k, "g1", lambda x: "4711" in x["content"]), "...allowed: it goes on in the group", sent()[k:]); ok(not any(x["chat_id"] == "main" for x in sent()[k:]), "...without a question in their own chat")
    k, n0 = len(sent()), len(calls("ask_owner")); say("@owui use the tool", chat_id="g1"); card(n0); decide("declined"); x = after(k, "g1", lambda x: "Tool said" in x["content"]); ok(x and "4711" not in x["content"], "...declined: it doesn't run", x)
    f.post("/ctl/set", json={"decision": "allowed", "reason": "owner"}); k = len(sent()); say("@owui use the tool", chat_id="g1"); x = after(k, "g1", lambda x: "Tool said" in x["content"]); ok(x and "4711" not in x["content"], "a server that can't show the card: it doesn't run", x); f.post("/ctl/set", json={"decision": "pending", "reason": ""})

    k, n0 = len(sent()), len(calls("ask_owner")); x = ask("@owui please look it up", chat="g1", user=P, pred=lambda x: "asked my owner" in x["content"]); ok(x and "asked my owner" in x["content"], "someone else's request for a tool goes to the owner", sent()[k:])
    r = calls("ask_owner")[-1]; ok(r["requester_id"] == "anna" and r["tool"] == "secret_number" and "confirm" not in r and r["details"].startswith("secret_number {"), "...also with the exact call", r)
    x = ask("@owui just chatting", chat="g1", user=P); ok(x and "just chatting" in x["content"], "...while the group's chat goes on", x); ok(not numbers(k), "...and nothing runs before")
    q = next(y for y in reversed(mod.get("/seen").json()) if "What it needs" in json.dumps(y["messages"])); ok("hello from me" not in json.dumps(q["messages"]) and q["model"] == "toy", "...from the plain model, without the owner's conversation", q["messages"])
    decide("allowed"); ok(after(k, "g1", lambda x: "4711" in x["content"]), "allowed: it's done", sent()[k:])
    k, n0 = len(sent()), len(calls("ask_owner")); say("@owui please look it up", chat_id="g1", user=P); card(n0); decide("expired"); time.sleep(3); ok(not numbers(k) and len(sent()) >= k + 2, "not answered in time: it isn't done, and they hear back", sent()[k:])
    f.post("/ctl/set", json={"decision": "allowed"}); k = len(sent()); say("@owui please look it up", chat_id="g1", user=P); ok(after(k, "g1", lambda x: "4711" in x["content"]) and not any("asked my owner" in x["content"] for x in sent()[k:]), "always allowed by the owner: done at once", sent()[k:]); f.post("/ctl/set", json={"decision": "pending"})

    k, n0 = len(sent()), len(calls("ask_owner")); say("@owui please look it up, and check with the owner", chat_id="g1", user=P); card(n0); decide("allowed"); q = until(lambda: next((x for x in sent()[k:] if x.get("buttons")), None))
    ok(q and q["chat_id"] == "main" and q["content"].startswith("About Anna's request in the group: Post the number"), "the model's own question about someone's request goes to the owner, in their own chat", sent()[k:])
    k = len(sent()); say("Post it", user=P, chat_id="g1"); time.sleep(2); ok(len(sent()) == k, "...only the owner can answer it"); say("Post it", answered_button=q["id"], button_index=0); x = after(k, "g1", lambda x: "Tool said" in x["content"]); ok(x and "Post it" in x["content"], "...and it goes on with their answer", sent()[k:])

    # groups, when Open WebUI can't hold a tool until it's approved
    cc = c.get("/api/v1/chats/config").json(); r = c.post("/api/v1/chats/config", json={**cc, "ENABLE_TOOL_PERMISSIONS": False}); ok(r.status_code == 200 and not c.get("/api/config").json()["features"]["enable_tool_permissions"], "(tool permissions off)", r.text[:300])
    k, n0 = len(sent()), len(calls("ask_owner")); x = ask("@owui hello again", chat="g1"); q = mod.get("/seen").json()[-1] ; ok(x and "hello again" in x["content"], "the owner still chats in the group", x)
    q = next(y for y in reversed(mod.get("/seen").json()) if "hello again" in json.dumps(y["messages"]) and y.get("stream")); ok([t["function"]["name"] for t in q["tools"]] == ["ask_owner"], "...with no tools", q.get("tools"))
    say("@owui use the tool", chat_id="g1"); r = card(n0); ok(r and r["confirm"] and r["summary"] == "get the secret number" and r["destructive"], "...a request that needs one gets a card first", r); time.sleep(2); ok(not numbers(k), "...and nothing runs before")
    decide("allowed"); ok(after(k, "g1", lambda x: "4711" in x["content"]), "...allowed: it's done", sent()[k:])
    k, n0 = len(sent()), len(calls("ask_owner")); x = ask("@owui please look it up", chat="g1", user=P); ok(x and "asked my owner" in x["content"] and calls("ask_owner")[-1]["tool"] == "use_tools", "someone else's request too", x); decide("declined"); ok(after(k, "g1", lambda x: "didn't OK" in x["content"]), "...declined: they're told")
    q = next((x for x in sent() if "each action by itself" in x.get("content", "")), None); ok(q and q["chat_id"] == "main" and [b["label"] for b in q["buttons"]] == ["Turn on", "Not now"] and len([x for x in sent() if "each action by itself" in x.get("content", "")]) == 1, "the owner is offered a card per action, once", q)
    k = len(sent()); say("Turn on", answered_button=q["id"], button_index=0); ok(after(k, pred=lambda x: x["content"].startswith("Done.")) and c.get("/api/v1/chats/config").json() == {**cc, "ENABLE_TOOL_PERMISSIONS": True, "ENABLE_TOOL_PERMISSIONS_AUTO": False}, "...Turn on: only that setting changes", c.get("/api/v1/chats/config").json())
    k, n0 = len(sent()), len(calls("ask_owner")); say("@owui use the tool", chat_id="g1"); r = card(n0); ok(r["tool"] == "secret_number", "...and the next card shows the exact action", r); decide("declined")
    ui = c.get("/api/v1/users/user/settings").json()["ui"]; c.post("/api/v1/users/user/settings/update", json={"ui": {**ui, "params": {}}}); ask("/model helper"); x = ask("use the tool", pred=lambda x: "Tool said" in x.get("content", "")); ok(x and "4711" in x["content"], "...while in the owner's own chat tools run as before", x)
    r = c.post("/api/v1/chats/config", json=cc); ui = c.get("/api/v1/users/user/settings").json()["ui"]; c.post("/api/v1/users/user/settings/update", json={"ui": {**ui, "params": {}}})

    # writing while it works
    ask("/model helper"); k = len(sent()); say("use the slow tool"); time.sleep(2.5); say("make it Tuesday instead"); x = after(k, pred=lambda x: "Tuesday" in x["content"], secs=40); ok(x, "a message written while it works joins the task", sent()[k:])
    q = next(y for y in reversed(mod.get("/seen").json()) if "Tuesday" in json.dumps(y["messages"]) and y.get("stream")); ok("4711" in json.dumps(q["messages"]), "...with what the tool found", q["messages"])
    seen = [json.dumps(y["messages"][-1]) for y in mod.get("/seen").json() if y.get("stream")]; ok(not any('"tool"' in m and "slow" in m for m in seen[-1:]), "...and the first plan isn't finished first", seen[-3:])
    x = ask("and now?"); ok(x and "and now?" in x["content"], "...and the chat goes on", x); ask("/new")
    k = len(sent()); say("tell me a long story"); until(lambda: any(x.get("streaming") for x in sent()[k:])); say("one more thing"); say("/stop"); time.sleep(6); ok(not any("one more thing" in x["content"] for x in sent()[k:]), "/stop also drops what was waiting", sent()[k:]); x = ask("ok?"); ok(x and "ok?" in x["content"], "...and the chat goes on", x)

    # what the model can do in BlueChatBox
    do = lambda op, a, **kw: ask(f"call:bluechatbox_{op} {json.dumps(a)}", pred=lambda x: "Tool said" in x.get("content", ""), **kw)
    t = c.get("/api/v1/tools/id/bluechatbox"); ok(t.status_code == 200 and len(t.json()["specs"]) == 16, "the BlueChatBox tool is in Open WebUI", t.text[:300])
    x = do("react", {"emoji": "🎉"}); ok(x and "Reacted" in x["content"] and calls("react_to_message")[-1]["emoji"] == "🎉", "it reacts to the message", x)
    x = do("read", {"limit": 3}); ok(x and "messages" in x["content"], "...reads the chat", x); x = do("search", {"query": "needle"}); ok(x and "the needle" in x["content"], "...searches it", x)
    x = do("pin", {"message_id": "a1"}); ok(x and calls("pin_message")[-1] == {"message_id": "a1"}, "...pins", x); x = do("edit", {"message_id": "a1", "text": "better"}); ok(x and "Edited" in x["content"], "...edits its messages", x)
    x = do("poll", {"question": "Lunch?", "options": ["Soup", "Rice"], "duration_hours": 2}); ok(x and calls("create_poll")[-1]["options"] == ["Soup", "Rice"] and calls("create_poll")[-1]["ends_after"] == "4h", "...posts a poll", x)
    x = do("set_about", {"about": "Hi"}); ok(x and calls("set_about")[-1]["about"] == "Hi", "...sets its About line", x); x = do("set_title", {"title": "Trip"}, chat="side", side_chat=True); ok(x and calls("set_chat_title")[-1] == {"chat_id": "side", "title": "Trip"}, "...names a side chat", x)
    k = len(sent()); say("quietly call:bluechatbox_new_chat " + json.dumps({"title": "Trip plans", "first_message": "Where to?"})); q = until(lambda: next((x for x in sent()[k:] if x.get("buttons")), None))
    ok(q and "Trip plans" in q["content"], "a new chat is asked for first", sent()[k:]); time.sleep(3); ok(len(sent()) == k + 1, "...and nothing else is said", sent()[k:])
    say("Move", answered_button=q["id"], button_index=0); ok(until(lambda: calls("new_chat")) and calls("new_chat")[-1]["first_message"] == "Where to?" and calls("new_chat")[-1]["approval_message_id"] == q["id"], "Move: it starts")
    def outside(text):
        u, a = str(uuid.uuid4()), str(uuid.uuid4())
        r = c.post("/api/chat/completions", json={"model": "toy", "stream": True, "session_id": "x", "tool_ids": ["bluechatbox"], "messages": [{"role": "user", "content": text}], "id": a, "parent_id": None, "user_message": {"id": u, "role": "user", "content": text, "childrenIds": [a], "parentId": None, "models": ["toy"]}, "features": {}, "background_tasks": {}})
        assert r.status_code == 200, r.text
    k = len(sent()); outside('call:bluechatbox_send {"text": "the download is done"}'); ok(after(k, pred=lambda x: x["content"] == "the download is done"), "from a chat in Open WebUI it can message the owner's phone", sent()[k:])
    k = len(calls("react_to_message")); outside('call:bluechatbox_react {"emoji": "x"}'); time.sleep(2); ok(len(calls("react_to_message")) == k, "...and nothing more than that")

    # voice notes from the model
    k = len(sent()); x = ask("/voice on"); ok(x and "set up" in x["content"], "/voice says when speech isn't set up", x)
    cfg = c.get("/api/v1/audio/config").json(); cfg["tts"]["ENGINE"] = "openai"; r = c.post("/api/v1/audio/config/update", json=cfg); ok(r.status_code == 200, "(speech set up)", r.text[:500])
    k = len(sent()); x = ask("/voice on", pred=lambda x: "Voice on" in x.get("content", "")); v = next((y for y in sent()[k:] if y.get("filename")), None); ok(x and v and v["filename"] == "Voice note 0:03.m4a" and v["mime_type"] == "audio/mp4", "/voice on: a voice note says hello", sent()[k:])
    k = len(sent()); say("tell me **aloud** https://a.b/c"); v = until(lambda: next((y for y in sent()[k:] if y.get("filename")), None)); ok(v and any("tell me aloud" in y.get("content", "").replace("*", "") for y in sent()[k:]), "answers come in writing and aloud"); ok("**" not in mod.get("/said").json()[-1] and "https" not in mod.get("/said").json()[-1], "...without markup and links")
    x = ask("/voice off"); k = len(sent()); ask("quiet"); time.sleep(2); ok(len(sent()) == k + 1, "/voice off")
    k = len(sent()); say("quietly call:bluechatbox_voice_note " + json.dumps({"text": "Good morning"})); ok(until(lambda: any(y.get("filename") for y in sent()[k:])) and mod.get("/said").json()[-1] == "Good morning", "asked for one, the model sends a voice note"); time.sleep(3); ok(len(sent()) == k + 1, "...and doesn't write it too", sent()[k:])

    # scheduled jobs
    ok(until(lambda: calls("set_capabilities")[-1]["scheduled"]), "BlueChatBox shows the Scheduled list for it")
    auto = lambda name, new, **kw: ask("call:manage_automation " + json.dumps({"method": "create", "automation": {"name": name, "action": {"type": "prompt", "prompt": f"say {name}", "new_chat": new}, "triggers": [{"type": "schedule", "rrule": "DTSTART:20270104T080000\nRRULE:FREQ=WEEKLY;BYDAY=MO"}]}}), pred=lambda x: "Tool said" in x.get("content", ""), **kw)
    x = auto("Weekly plan", True); ok(x and "success" in x["content"], "asked in BlueChatBox, the model makes an automation", x)
    jobs = lambda: (calls("report_scheduled_jobs") or [{"jobs": []}])[-1]["jobs"]; j = until(lambda: jobs() and jobs()[0], 30); ok(j and j["title"] == "Weekly plan" and j["schedule"] == "Every Monday at 08:00" and not j["paused"] and j["next_run_at"].startswith("2027-01-04"), "...and it shows in the app's Scheduled list", calls("report_scheduled_jobs"))
    run = lambda i: c.post(f"/api/v1/automations/{i}/run"); k = len(sent()); r = run(j["job_id"]); ok(r.status_code == 200, "(it runs)", r.text); x = after(k, pred=lambda x: "say Weekly plan" in x["content"], secs=40); ok(x and x["content"].startswith("⏰ *Weekly plan*"), "its result arrives in BlueChatBox", sent()[k:])
    time.sleep(12); ok(len([y for y in sent()[k:] if "Weekly plan" in y["content"]]) == 1, "...once"); ask("what did you post?"); q = mod.get("/seen").json()[-1]; ok("just posted this here" in json.dumps(q["messages"]), "...and the model knows about it")
    x = auto("Side job", False, chat="side", side_chat=True); s = until(lambda: next((y for y in jobs() if y["title"] == "Side job"), None)); ok(s and s["chat_id"] == "side", "one made in a side chat belongs there", jobs())
    k = len(sent()); run(s["job_id"]); ok(after(k, "side", lambda x: "say Side job" in x["content"], 40), "...and reports there", sent()[k:]); x = ask("next", chat="side", side_chat=True); ok(x and "next" in x["content"], "...and the chat goes on", x)
    f.post("/ctl/event", json={"type": "job.pause", "job_id": j["job_id"]}); ok(until(lambda: next((y for y in jobs() if y["job_id"] == j["job_id"]), {}).get("paused")), "pausing from the app"); ok(not c.get(f"/api/v1/automations/{j['job_id']}").json()["is_active"], "...pauses it in Open WebUI")
    f.post("/ctl/event", json={"type": "job.resume", "job_id": j["job_id"]}); ok(until(lambda: c.get(f"/api/v1/automations/{j['job_id']}").json()["is_active"]), "resuming too")
    f.post("/ctl/event", json={"type": "chat.deleted", "chat_id": "side"}); ok(until(lambda: next((y for y in jobs() if y["title"] == "Side job"), {}).get("paused")), "its chat deleted: the job is paused", jobs())
    f.post("/ctl/event", json={"type": "job.resume", "job_id": s["job_id"], "move_to_chat_id": "main"}); ok(until(lambda: "chat_id" not in next((y for y in jobs() if y["title"] == "Side job"), {"chat_id": 1})), "...and can be moved to another chat", jobs())
    f.post("/ctl/event", json={"type": "job.delete", "job_id": s["job_id"]}); ok(until(lambda: c.get(f"/api/v1/automations/{s['job_id']}").status_code == 404), "deleting from the app deletes it"); c.delete(f"/api/v1/automations/{j['job_id']}/delete"); ok(until(lambda: jobs() == [], 30), "deleted in Open WebUI: it leaves the list", jobs())
    other = c.post("/api/v1/automations/create", json={"name": "Private", "data": {"triggers": [], "action": {"type": "prompt", "prompt": "say private", "model_id": "toy"}}}).json(); k = len(sent()); run(other["id"]); time.sleep(12); ok(not any("private" in y.get("content", "") for y in sent()[k:]) and jobs() == [], "automations made elsewhere stay out of BlueChatBox")

    # going on in Open WebUI, chats deleted there, restarts and outages
    x = ask("first"); link = json.loads((Path(TMP) / "bluechatbox" / "state.json").read_text())["openwebui_chats"]["main"]; c.delete(f"/api/v1/chats/{link}")
    x = ask("after the delete"); ok(x and "(message no. 1)" in x["content"], "a chat deleted in Open WebUI starts over", x)
    f.post("/ctl/event", json={"type": "chat.cleared", "chat_id": "main"}); time.sleep(1); x = ask("cleared?"); ok(x and "(message no. 1)" in x["content"], "clearing the chat in BlueChatBox starts fresh", x)
    f.post("/ctl/set", json={"down": True}); time.sleep(4); f.post("/ctl/set", json={"down": False}); x = ask("back?", secs=40); ok(x, "BlueChatBox away for a moment: it comes back")
    k = len(sent()); say("tell me a long story"); until(lambda: any(x.get("streaming") for x in sent()[k:])); down(srv); srv = up()
    ok(after(k, pred=lambda x: "word399" in x["content"], secs=90), "Open WebUI restarted in the middle of an answer: it's answered again", sent()[k:]); ok(not [x for x in sent()[k:] if x.get("streaming") and not x.get("streaming_done")], "...and no half answer is left")
    c.post("/api/v1/functions/id/bluechatbox/toggle"); k = len(sent()); say("anyone?"); time.sleep(4); ok(len(sent()) == k, "switched off: no answers"); c.post("/api/v1/functions/id/bluechatbox/toggle"); ok(after(k, pred=lambda x: "anyone?" in x["content"]), "switched on again: it answers what came in meanwhile")
    f.post("/ctl/set", json={"removed": True}); ok(until(lambda: "was removed in BlueChatBox" in status(), 40), "removed in BlueChatBox: the settings say so", status()); s = st()["signups"]; time.sleep(3); ok(st()["signups"] == s, "...and it doesn't make a new account by itself")
    f.post("/ctl/set", json={"removed": False}); c.post("/api/v1/functions/id/bluechatbox/toggle"); c.post("/api/v1/functions/id/bluechatbox/toggle"); ok(until(lambda: "claim/xyz" in status()), "off and on: a new link", status())
    if os.name != "nt": ok(oct((Path(TMP) / "bluechatbox" / "state.json").stat().st_mode)[-3:] == "600", "the sign-in file is only readable by its owner")
    print(f"\nAll {n} checks passed.")
finally:
    for p in (srv, fakes):
        if p and p.poll() is None: p.kill()
