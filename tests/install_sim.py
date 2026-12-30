"""Installing as a person would: the package isn't there, and at first can't be fetched. Then two Open WebUI servers on
one data folder: only one of them may connect.

pip sees only one folder, not PyPI: the released package is there, and this has to test the wheel in dist/.

Run: python tests/install_sim.py   (with open-webui installed, this package NOT installed, and its wheel in dist/)
"""
import json, os, shutil, subprocess, sys, tempfile, time
from pathlib import Path
import httpx

HERE = Path(__file__).resolve().parent; TMP = tempfile.mkdtemp(); WH = Path(tempfile.mkdtemp()); n = 0
ENV = {**os.environ, "DATA_DIR": TMP, "WEBUI_SECRET_KEY": "test-only-" + "x" * 40, "HF_HUB_OFFLINE": "1", "ENABLE_OLLAMA_API": "false", "ENABLE_API_KEYS": "true", "OPENAI_API_BASE_URL": "http://127.0.0.1:9101/v1",
       "OPENAI_API_KEY": "x", "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost", "BLUECHATBOX_BASE_URL": "http://127.0.0.1:9100", "PIP_FIND_LINKS": str(WH), "PIP_NO_INDEX": "1", "BYPASS_EMBEDDING_AND_RETRIEVAL": "true", "RAG_EMBEDDING_ENGINE": "openai"}
LOG = open(f"{TMP}/server.log", "a"); f = httpx.Client(base_url="http://127.0.0.1:9100", timeout=30, trust_env=False)
def ok(cond, label, more=""):
    global n
    if not cond: print("FAIL:", label, str(more)[:1500], f"\nlog: {TMP}/server.log"); raise SystemExit(1)
    n += 1; print("ok:", label)
def until(fn, secs=30, step=0.2):
    end = time.time() + secs
    while time.time() < end:
        try: r = fn()
        except httpx.HTTPError: r = None
        if r: return r
        time.sleep(step)
def server(port):
    p = subprocess.Popen([shutil.which("open-webui", path=os.pathsep.join([str(Path(sys.executable).parent), str(Path(sys.executable).parent / "Scripts")])), "serve", "--port", str(port)], env=ENV, stdout=LOG, stderr=LOG, cwd=TMP)
    c = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60, trust_env=False)
    if not until(lambda: c.get("/health").status_code == 200, 180, 1): raise SystemExit("didn't start")
    return p, c
def sent(): return list(f.get("/ctl/state").json()["sent"].values())
ps = [subprocess.Popen([sys.executable, str(HERE / "fakes.py")], stdout=LOG, stderr=LOG)]
try:
    ok(subprocess.run([sys.executable, "-c", "import open_webui_bluechatbox"], capture_output=True, cwd=TMP).returncode != 0, "(the package isn't installed)")
    subprocess.run([sys.executable, "-m", "pip", "download", "-q", "--no-deps", "-d", str(WH), "bluechatbox-mls>=0.1.4"], check=True)
    p, c = server(9200); ps.append(p)
    r = c.post("/api/v1/auths/signup", json={"name": "Tony", "email": "tony@test.local", "password": "test-pass-1234"}).json(); c.headers["Authorization"] = "Bearer " + r["token"]
    key = c.post("/api/v1/auths/api_key").json()["api_key"]; I = "/api/v1/functions/id/bluechatbox"
    c.post("/api/v1/functions/create", json={"id": "bluechatbox", "name": "BlueChatBox", "content": (HERE.parent / "function" / "bluechatbox.py").read_text(), "meta": {"description": "x"}})
    c.post(I + "/valves/update", json={"api_key": key}); c.post(I + "/toggle"); st = lambda: (c.get(I + "/valves").json() or {}).get("status") or ""
    ok(until(lambda: "Couldn't install" in st(), 60), "the package can't be fetched: the settings say so", st()); ok(c.get(I).json()["is_active"], "...and the function stays on")
    for w in (HERE.parent / "dist").glob("*.whl"): shutil.copy(w, WH)
    ok(until(lambda: "claim/xyz" in st(), 90), "once it can: it installs itself and connects, without a restart", st())
    f.post("/ctl/set", json={"claimed": True}); ok(until(sent), "approved, it says hello")
    p2, c2 = server(9201); ps.append(p2); c2.headers["Authorization"] = c.headers["Authorization"]; time.sleep(4)
    k = len(sent()); f.post("/ctl/say", json={"content": "just once"}); until(lambda: len(sent()) > k); time.sleep(4); ok(len([x for x in sent()[k:] if "just once" in x["content"]]) == 1, "two server processes: one answer", sent()[k:])
    c2.post(I + "/valves/update", json={**{a: b for a, b in c2.get(I + "/valves").json().items() if b is not None}, "model": "other-model"})
    ok(until(lambda: (f.post("/ctl/say", json={"content": "which model"}), time.sleep(3), "[other-model]" in sent()[-1]["content"])[2], 60), "settings changed in one process reach the other")
    p.terminate(); p.wait(60); k = len(sent()); f.post("/ctl/say", json={"content": "still there"}); ok(until(lambda: any("still there" in x["content"] for x in sent()[k:]), 60), "one process ends: the other takes over")
    c2.post(I + "/toggle"); time.sleep(1); k = len(sent()); f.post("/ctl/say", json={"content": "off now"}); time.sleep(4); ok(len(sent()) == k, "switched off: quiet")
    print(f"\nAll {n} checks passed.")
finally:
    for p in ps:
        if p.poll() is None: p.kill()
