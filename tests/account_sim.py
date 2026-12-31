"""Whose account answers: two admins, a function deleted and added again, an admin who stops being one, a new password.

Run: python tests/account_sim.py   (like live_sim.py)
"""
import subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# the helpers of live_sim.py, without its checks
src = (HERE / "live_sim.py").read_text(); src = src[: src.index("\nsubprocess.run([\"ffmpeg\"")]
g = {"__file__": str(HERE / "live_sim.py"), "__name__": "helpers"}; exec(compile(src, "live_sim.py", "exec"), g)
globals().update({k: v for k, v in g.items() if not k.startswith("__")})
F = "/api/v1/functions/id/bluechatbox"; CODE = (HERE.parent / "function" / "bluechatbox.py").read_text()

def as_(token): c.headers["Authorization"] = "Bearer " + token
def add(): r = c.post("/api/v1/functions/create", json={"id": "bluechatbox", "name": "BlueChatBox", "content": CODE, "meta": {"description": "x"}}); assert r.status_code == 200, r.text
def on(want=True):
    if c.get(F).json()["is_active"] != want: c.post(F + "/toggle")
def titles(): return [x["title"] for x in mychats()]

fakes = subprocess.Popen([sys.executable, str(HERE / "fakes.py")], stdout=LOG, stderr=LOG); srv = None
try:
    until(lambda: f.get("/ctl/state").status_code == 200); srv = up()
    a = c.post("/api/v1/auths/signup", json={"name": "Ann", "email": "ann@test.local", "password": "test-pass-1234"}).json(); as_(a["token"])
    time.sleep(1.1)  # the first admin is the oldest account, by the second
    b = c.post("/api/v1/auths/add", json={"name": "Ben", "email": "ben@test.local", "password": "test-pass-1234", "role": "admin"}).json()
    b = c.post("/api/v1/auths/signin", json={"email": "ben@test.local", "password": "test-pass-1234"}).json()
    add(); on(); ok(until(lambda: "Ann's account" in status()), "Ann switches it on: it's for her account", status())
    ok(until(lambda: "Connect BlueChatBox" in titles()), "...and the link is in her chats")
    for _ in range(12):  # settings saved while it's making the contact and the chat
        on(False); time.sleep(0.3); (Path(TMP) / "bluechatbox" / "state.json").unlink(missing_ok=True); [c.delete(f"/api/v1/chats/{x['id']}") for x in mychats()]; k = st()["signups"]
        on(); time.sleep(0.02 * _); valves(streaming=bool(_ % 2)); until(lambda: "Connect BlueChatBox" in titles()); time.sleep(1.2)
        if titles().count("Connect BlueChatBox") != 1 or st()["signups"] != k + 1: ok(False, "one contact, one chat", (titles(), st()["signups"] - k))
    ok(True, "settings saved at any moment while it connects: still one contact and one chat"); k = st()["signups"]
    as_(b["token"]); on(False); time.sleep(1); on(); ok(until(lambda: "Ben's account" in status()), "nobody approved it yet and Ben switches it on: a new link, for his account", status()); ok(st()["signups"] == k + 1, "...with a new contact")
    ok(until(lambda: "Connect BlueChatBox" in titles()), "...in his chats")
    as_(a["token"]); on(False); time.sleep(1); on(); ok(until(lambda: "Ann's account" in status()), "and back to Ann")
    f.post("/ctl/set", json={"claimed": True}); ok(until(lambda: "Connected to" in status()), "approved"); x = ask("from ann"); ok(x and "from ann" in x["content"], "a message is answered", x)
    mine = len(mychats())
    as_(b["token"]); theirs = len(mychats()); on(False); time.sleep(1); on(); valves(streaming=False); time.sleep(2); k = st()["signups"]; ok(until(lambda: "Connected to" in status()), "Ben switches it off and on and changes a setting")
    x = ask("still ann?", chat="side", side_chat=True); ok(x, "...it still answers"); ok(len(mychats()) == theirs and st()["signups"] == k, "...not with his account")
    as_(a["token"]); ok(until(lambda: len(mychats()) > mine), "...but with Ann's")
    r = c.post("/api/v1/auths/update/password", json={"password": "test-pass-1234", "new_password": "test-pass-5678"}); ok(r.status_code == 200, "Ann changes her password", r.text); x = ask("after the password"); ok(x and "after the password" in x["content"], "...it still answers", x)
    a = c.post("/api/v1/auths/signin", json={"email": "ann@test.local", "password": "test-pass-5678"}).json(); as_(a["token"])
    down(srv); srv = up(); ok(until(lambda: "Connected to" in status()), "after a restart it connects by itself"); x = ask("after the restart"); ok(x and "after the restart" in x["content"], "...and answers", x)
    down(srv); p = Path(TMP) / "bluechatbox" / "state.json"; old = json.loads(p.read_text()); p.write_text(json.dumps({k: v for k, v in old.items() if k not in ("owui_user", "owui_name", "added")})); srv = up()  # as 0.1 left it
    ok(until(lambda: "Connected to" in status()), "a connection made by 0.1, its key taken out: goes on"); k = st()["signups"]; x = ask("from 0.1"); ok(x and "from 0.1" in x["content"] and st()["signups"] == k and json.loads(p.read_text()).get("owui_user") == a["id"], "...as the same person", x)
    as_(b["token"])
    r = c.post(F.replace("/id/bluechatbox", "") + "/id/bluechatbox/toggle"); time.sleep(1)  # off
    c.delete(F + "/delete"); add(); on(); ok(until(lambda: "Ben's account" in status()), "deleted, and Ben adds it again: a new contact, for him", status())
    f.post("/ctl/set", json={"claimed": True}); ok(until(lambda: "Connected to" in status()), "approved")
    as_(a["token"]); r = c.post(f"/api/v1/users/{b['id']}/update", json={"role": "user", "name": "Ben", "email": "ben@test.local", "profile_image_url": "/user.png"}); ok(r.status_code == 200, "Ben is no longer an admin", r.text)
    down(srv); srv = up(); ok(until(lambda: "off and on" in status()), "...it no longer works with his account", status()); k = len(sent()); say("anyone?"); time.sleep(4); ok(len(sent()) == k, "...and doesn't answer")
    print("\nAll account checks passed.")
finally:
    for p in (srv, fakes):
        if p and p.poll() is None: p.kill()
