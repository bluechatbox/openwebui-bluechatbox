"""The function in a real Open WebUI, with a pretend BlueChatBox and a pretend model (fakes.py).

Run: python tests/live_sim.py   (needs open-webui and this package installed; takes a few minutes)
"""
import base64, json, os, signal, subprocess, sys, tempfile, time
from pathlib import Path
import httpx

HERE = Path(__file__).resolve().parent; TMP = tempfile.mkdtemp(); n = 0
ENV = {**os.environ, "DATA_DIR": TMP, "WEBUI_SECRET_KEY": "test-only-" + "x" * 40, "HF_HUB_OFFLINE": "1", "ENABLE_OLLAMA_API": "false", "ENABLE_API_KEYS": "true",
       "OPENAI_API_BASE_URL": "http://127.0.0.1:9101/v1", "OPENAI_API_KEY": "x", "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
       "BLUECHATBOX_BASE_URL": "http://127.0.0.1:9100", "AUDIO_STT_ENGINE": "openai", "AUDIO_STT_OPENAI_API_BASE_URL": "http://127.0.0.1:9101/v1", "AUDIO_STT_OPENAI_API_KEY": "x", "AUDIO_STT_MODEL": "whisper", "RAG_EMBEDDING_ENGINE": "openai",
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
def down(p): p.send_signal(signal.SIGTERM); p.wait(60)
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

fakes = subprocess.Popen([sys.executable, str(HERE / "fakes.py")], stdout=LOG, stderr=LOG); srv = None
try:
    until(lambda: f.get("/ctl/state").status_code == 200); srv = up()
    r = c.post("/api/v1/auths/signup", json={"name": "Tony", "email": "tony@test.local", "password": "test-pass-1234"}).json(); c.headers["Authorization"] = "Bearer " + r["token"]
    code = (HERE.parent / "function" / "bluechatbox.py").read_text()
    r = c.post("/api/v1/functions/create", json={"id": "bluechatbox", "name": "BlueChatBox", "content": code, "meta": {"description": "x"}}); ok(r.status_code == 200 and r.json()["type"] == "event", "Open WebUI takes the function", r.text)
    spec = c.get("/api/v1/functions/id/bluechatbox/valves/spec").json(); ok("api_key" in spec["properties"], "its settings show")
    ok(c.post("/api/v1/functions/id/bluechatbox/toggle").json()["is_active"], "it switches on")
    ok(until(lambda: "API key" in status()), "without an API key, the settings say what to do", status()); ok(st()["signups"] == 0, "...and no BlueChatBox account is made yet")
    valves(api_key="sk-wrong"); ok(until(lambda: "refused this API key" in status()), "a wrong key is named as such", status())
    key = c.post("/api/v1/auths/api_key").json()["api_key"]; valves(api_key=key)
    ok(until(lambda: "claim/xyz" in status() and "ABC-123" in status()), "with a key: the link and the code show in the settings", status())
    ch = until(lambda: next((x for x in mychats() if x["title"] == "Connect BlueChatBox"), None)); ok(ch, "...and as a chat in the sidebar")
    note = lambda: list(c.get(f"/api/v1/chats/{ch['id']}").json()["chat"]["history"]["messages"].values())[0]["content"]
    ok("claim/xyz" in note() and "ABC-123" in note(), "...with the link in it"); ok(st()["signups"] == 1, "one account was made")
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
    k = len(sent()); say("one"); say("two"); say("three"); ok(after(k, pred=lambda x: "said: three" in x["content"]) and [w for x in sent()[k:] for w in ("one", "two", "three") if f"said: {w} " in x["content"]] == ["one", "two", "three"], "messages sent quickly are answered in order", sent()[k:])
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
    tool = 'class Tools:\n    def secret_number(self, why: str) -> str:\n        """Get the secret number.\n        :param why: reason"""\n        return "the number is 4711"\n'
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
    q = next(y for y in reversed(mod.get("/seen").json()) if "Anna" in json.dumps(y["messages"])); ok(not q.get("tools") and "just chatting" in json.dumps(q["messages"]), "...without any tools, knowing what was said before", q); ok(q["model"] == "toy", "...from the plain model")
    ok(not any("Anna" in t["title"] for t in mychats()) and "fresh" not in json.dumps(q["messages"]), "...and nothing of the owner's chats")
    k = len(sent()); say("/model other-model", chat_id="g1", user=P); time.sleep(2); ok(len(sent()) == k, "others can't use the commands")
    x = ask("@owui hello from me", chat="g1"); ok(x and "hello from me" in x["content"], "the owner is answered there too", x)
    k = len(sent()); say("hi there", user=P); time.sleep(2); ok(len(sent()) == k, "a stranger in the owner's own chat is ignored")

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
    ok(oct((Path(TMP) / "bluechatbox" / "state.json").stat().st_mode)[-3:] == "600", "the sign-in file is only readable by its owner")
    print(f"\nAll {n} checks passed.")
finally:
    for p in (srv, fakes):
        if p and p.poll() is None: p.kill()
