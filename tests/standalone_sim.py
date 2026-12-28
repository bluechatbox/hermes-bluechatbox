"""Offline test: sends outside the gateway's own connection (cron's fallback, tools) keep the encryption policy.

The plugin is installed in a throwaway Hermes home and loaded by Hermes itself; jobs go through Hermes's own
cron delivery (live adapter first, then the standalone sender). BlueChatBox is a stand-in that would accept
anything, so what stops a plain message here is the plugin.

  PYTHONPATH=~/.hermes/hermes-agent python tests/standalone_sim.py              every check
  PYTHONPATH=~/.hermes/hermes-agent python tests/standalone_sim.py --windows    as on Windows: no bluechatbox-mls,
                                                                                no fcntl (on Windows itself, always)
"""
import asyncio, functools, json, os, shutil, sys, tempfile, threading, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REAL = sys.platform == "win32"             # on Windows nothing is pretended
WINDOWS = REAL or "--windows" in sys.argv
HOME = Path(tempfile.mkdtemp(prefix="bcb-solo-"))
os.environ["HERMES_HOME"] = str(HOME)
shutil.copytree(ROOT, HOME / "plugins" / "bluechatbox", ignore=shutil.ignore_patterns(".git", "tests", "__pycache__"))
(HOME / "config.yaml").write_text("plugins:\n  enabled: [bluechatbox]\nplatforms:\n  bluechatbox:\n    enabled: true\n")
if WINDOWS and not REAL:
    class NoWheel:
        def find_spec(self, name, path=None, target=None):
            if name == "bcb_mls":
                raise ImportError("no wheel for this computer")
    sys.meta_path.insert(0, NoWheel()); sys.modules.pop("bcb_mls", None)

n = 0
def ok(cond, label):
    global n
    if not cond:
        print("FAIL:", label); sys.exit(1)
    n += 1; print("ok:", label)

MAIN, SIDE, GROUP = (f"{i}{i}{i}{i}{i}{i}{i}{i}-1111-4111-8111-111111111111" for i in (1, 2, 3))

# A new Hermes home would first get its own dependencies installed; this Python has them already.
import hermes_cli.venv_sync, pm.environments
hermes_cli.venv_sync.prepare_launch = lambda *a, **k: None
pm.environments.activate_dependencies = lambda *a, **k: None

from hermes_cli.plugins import discover_plugins
discover_plugins()
A = next(m for k, m in sys.modules.items() if k.endswith("bluechatbox.adapter"))
pkg = A.__name__.rsplit(".", 1)[0]
C, E = sys.modules[pkg + ".client"], sys.modules[pkg + ".e2e"]
from gateway.platform_registry import platform_registry
from gateway.config import Platform, PlatformConfig
ok(platform_registry.is_registered("bluechatbox"), "Hermes loads the plugin and registers the platform")
if WINDOWS:
    ok(not E.available(), "without the encryption package")
if WINDOWS and not REAL:
    import builtins; _imp = builtins.__import__
    def no_fcntl(name, *a, **k):
        if name == "fcntl" and (a and a[0] or {}).get("__name__") == C.__name__:
            raise ImportError(name)
        return _imp(name, *a, **k)
    builtins.__import__ = no_fcntl

state = {"agent_id": "agent-1", "agent_name": "Hermes", "owner_user_id": "owner-1", "owner_chat_id": MAIN,
         "refresh_token": "r", "access_token": "a", "access_expires_at": time.time() + 9e6}
C.save_state(state)
ok(C.load_state()["owner_chat_id"] == MAIN, "the sign-in is saved and read")

class Server:
    on, silent, list_fails, on_after = {}, False, False, None
    plain, asked = [], 0
srv = Server()

async def call_raw(self, name, args=None, timeout=60.0):
    args = args or {}
    if name == "e2e":
        srv.asked += 1
        if srv.silent: raise C.BcbError("server unreachable")
        if srv.on_after is not None and srv.asked > srv.on_after: srv.on = {MAIN: True, SIDE: True}
        on = srv.on.get(args["chat_id"], False)
        return {"available": True, "on": on, "generation": 2, "epoch": 1, **({"group_chat_id": MAIN} if on else {})}
    if name == "list_owner_chats":
        if srv.list_fails: raise C.BcbError("server unreachable")
        return {"chats": [{"chat_id": MAIN, "is_main": True}, {"chat_id": SIDE}]}
    if name in ("send_message", "send_file"):
        srv.plain.append((name, args["chat_id"], args.get("content") or args.get("filename")))
        return {"message": {"id": f"m{len(srv.plain)}"}}
    return {}
C.BcbClient.call_raw = call_raw

folder = C.state_dir() / "e2e"
def saved(**st):
    """What this computer remembers from when the gateway last ran."""
    shutil.rmtree(folder, ignore_errors=True)
    if st: folder.mkdir(parents=True); (folder / "state.json").write_text(json.dumps(st))
def reset(enc=(), silent=False, list_fails=False, on_after=None, **st):
    srv.on, srv.silent, srv.list_fails, srv.on_after = {c: True for c in enc}, silent, list_fails, on_after
    srv.plain, srv.asked = [], 0
    saved(**st)

file = HOME / "cache" / "images"; file.mkdir(parents=True, exist_ok=True); file = file / "chart.png"; file.write_bytes(b"\x89PNG....")
def solo(chat, text="the report", files=(file,)):
    return asyncio.run(A._standalone_send(None, chat, text, media_files=[str(f) for f in files]))
kinds = lambda: [k for k, _, _ in srv.plain]
SEEN = dict(on={MAIN: True}, need={MAIN: 2})

# --- the standalone sender on its own ------------------------------------------------------------------
reset()
r = solo(MAIN)
ok(r.get("success") and kinds() == ["send_message", "send_file"], "unencrypted chat: text and file are sent as before")
reset(enc=[MAIN, SIDE])
r = solo(MAIN)
ok("encrypted" in r.get("error", "") and not srv.plain, "encrypted chat: refused, nothing sent")
ok(r.get("retryable") is True, "...and Hermes is told nothing went out, so the gateway may try again")
if WINDOWS: ok("bluechatbox-mls" in r["error"], "...saying the package isn't on this computer")
ok("encrypted" in solo(MAIN, text="").get("error", "") and not srv.plain, "a file on its own: refused too")
ok("encrypted" in solo(SIDE).get("error", "") and not srv.plain, "a side chat: refused, and not sent to the main chat instead")
reset(**SEEN)
r = solo(MAIN)
ok("signed confirmation" in r.get("error", "") and not srv.plain, "the server says off, but the owner's notice was never checked: held")
ok("signed confirmation" in solo(SIDE).get("error", "") and not srv.plain, "...the same for a side chat")
ok(json.loads((folder / "state.json").read_text()) == SEEN and [p.name for p in folder.iterdir()] == ["state.json"], "the saved policy is only read, never changed")
ok(solo(GROUP).get("success") and kinds() == ["send_message", "send_file"], "a group with other people isn't covered by the owner's switch: sent")
reset(list_fails=True, **SEEN)
ok("signed confirmation" in solo(GROUP).get("error", "") and not srv.plain, "can't tell whose chat it is: treated as the owner's")
reset(silent=True, **SEEN)
ok(solo(MAIN).get("error") and not srv.plain, "server silent, saved as encrypted: refused")
reset(silent=True)
ok("Couldn't check" in solo(MAIN).get("error", "") and not srv.plain, "server silent, nothing saved: refused")
reset(on_after=1)
r = solo(MAIN)
ok(kinds() == ["send_message"] and r.get("error") and not r.get("retryable"), "switched on between the text and its file: the file is refused, and nothing is sent twice")

# --- Hermes's own cron delivery: the gateway's send is refused, then the fallback -----------------------
from cron.scheduler import _deliver_result
loop = asyncio.new_event_loop(); threading.Thread(target=loop.run_forever, daemon=True).start()
live = A.BlueChatBoxAdapter(PlatformConfig(enabled=True))
live._state = C.load_state(); live._mark_connected() if hasattr(live, "_mark_connected") else None
async def attach():
    live._client = C.BcbClient(live._state)
    live._client.e2e = E.E2e(live._client, live._state, folder, lambda s: None)   # as the gateway, before encryption is ready
asyncio.run_coroutine_threadsafe(attach(), loop).result()

lanes = []
send, alone = live.send, A._standalone_send
async def live_send(*a, **k):
    r = await send(*a, **k); lanes.append(("gateway", r.success)); return r
@functools.wraps(alone)  # Hermes reads the signature to know which options it takes
async def alone_send(*a, **k):
    r = await alone(*a, **k); lanes.append(("fallback", bool(r.get("success")))); return r
live.send = live_send
platform_registry.get("bluechatbox").standalone_sender_fn = alone_send

def job(chat, text):
    lanes.clear()
    return _deliver_result({"id": "j1", "name": "Morning", "deliver": f"bluechatbox:{chat}"}, text, adapters={Platform("bluechatbox"): live}, loop=loop)

reset()
err = job(MAIN, "good morning")
ok(not err and lanes == [("gateway", True)] and kinds() == ["send_message"], "unencrypted: the job goes out through the gateway")
for label, kw in (("encrypted", dict(enc=[MAIN, SIDE])), ("held", SEEN), ("encrypted as saved, server silent", dict(silent=True, **SEEN))):
    for chat in (MAIN, SIDE):
        reset(**kw)
        err = job(chat, f"secret figures\nMEDIA:{file}")
        ok(lanes and lanes[0] == ("gateway", False) and ("fallback", False) in lanes, f"{label}, {'main' if chat == MAIN else 'side'} chat: the gateway's send is refused, Hermes falls back, the fallback is refused")
        ok(err and not srv.plain, "...no text and no file went out, and the job reports the failure")
loop.call_soon_threadsafe(loop.stop)
shutil.rmtree(HOME, ignore_errors=True)
print(f"\nAll {n} checks passed.")
