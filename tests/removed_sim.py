"""Offline test: the owner removes the agent in BlueChatBox while Hermes runs (or BlueChatBox only hiccups).

Run: PYTHONPATH=~/.hermes/hermes-agent python tests/removed_sim.py
"""
import argparse, asyncio, builtins, contextlib, importlib.util, io, logging, os, sys, tempfile, types
from pathlib import Path

os.environ["HERMES_HOME"] = tempfile.mkdtemp()
ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "tests"))
from standin import BASE, EARLY, first_look, st, state
pkg = types.ModuleType("bcbplug"); pkg.__path__ = [str(ROOT)]; sys.modules["bcbplug"] = pkg
def load(n):
    spec = importlib.util.spec_from_file_location(f"bcbplug.{n}", ROOT / f"{n}.py"); m = importlib.util.module_from_spec(spec)
    sys.modules[f"bcbplug.{n}"] = m; spec.loader.exec_module(m); return m
adapter = load("adapter"); cli = load("cli"); client = sys.modules["bcbplug.client"]
from gateway.config import PlatformConfig
class _P(str):
    @property
    def value(self): return str(self)
adapter.Platform = _P
adapter.RECONNECT_BACKOFF = [0.1]; client.REMOVED_GAP = 0.05
logging.getLogger().setLevel(logging.CRITICAL)
n = 0
def ok(c, label):
    global n
    if not c: print("FAIL:", label); sys.exit(1)
    n += 1; print("ok:", label)

def expire(x):  # the hour is over: the next call has to renew
    x._state["access_expires_at"] = 0; client._write_state(x._state)

async def up(tries=6):
    adapter.AUTH_TRIES = tries
    a = adapter.BlueChatBoxAdapter(PlatformConfig()); a.fatal = []
    a._set_fatal_error = lambda code, text, retryable=True: a.fatal.append((code, text, retryable))
    async def note(): a.fatal.append("told")
    a._notify_fatal_error = note
    a.up = await a.connect(); return a

async def run_cli(fn, *a, answers=()):
    out, it = io.StringIO(), iter(answers); real = builtins.input
    builtins.input = lambda p="": next(it)
    try:
        with contextlib.redirect_stdout(out): r = await fn(*a)
    finally: builtins.input = real
    return r, out.getvalue()

async def main():
    client.save_state(state()); a = await up(); ok(a.up, "connected")
    st.mode = "refused"; st.status = "old"; await asyncio.sleep(1.5)
    ok(client.load_state() and not a.fatal, "refused, and BlueChatBox can't say more: it keeps trying and keeps the sign-in")
    st.status = "once"; await asyncio.sleep(0.6); st.status = "once"; await asyncio.sleep(2); ok(client.load_state() and not a.fatal, "one \"removed\" that isn't confirmed: the sign-in stays")
    st.mode = "down"; st.status = "removed"; await asyncio.sleep(1.2); ok(client.load_state(), "BlueChatBox is down: the sign-in stays")
    st.mode = "ok"; await asyncio.sleep(0.4)
    # the hourly renewal is refused twice, then works
    st.mode = "refused"; st.status = "old"; expire(a); await asyncio.sleep(0.25); st.mode = "ok"; await asyncio.sleep(0.6)
    ok(not a.fatal and a._running, "a refused renewal that works a moment later doesn't stop Hermes")
    st.mode = "refused"; st.status = "removed"; await asyncio.sleep(1.5)
    ok(client.load_state() is None and a.fatal and a.fatal[0][0] == "bluechatbox_removed" and a.fatal[0][2] is False and "told" in a.fatal, "really removed: the sign-in is forgotten and Hermes is told, once and for all")
    ok('"FOX" was removed in BlueChatBox' in a.fatal[0][1] and "hermes bluechatbox connect" in a.fatal[0][1], "...with what to do")
    await a.disconnect(); a._save(state()); ok(client.load_state() is None, "...and nothing brings the old sign-in back"); c = len(st.calls); await asyncio.sleep(0.5); ok(len(st.calls) == c, "...nor asks BlueChatBox again")

    client._write_state(state("two", access_expires_at=0)); a = await up(); ok(not a.up and a.fatal[0][0] == "bluechatbox_removed" and client.load_state() is None, "removed while Hermes was off: starting it says so"); await a.disconnect()
    st.mode = "ok"; client.save_state(state("three")); a = await up(3); st.mode = "refused"; st.status = "old"; expire(a); await asyncio.sleep(1)
    ok(a.fatal and a.fatal[0][0] == "bluechatbox_auth" and client.load_state(), "renewal refused again and again: it stops as before, and keeps the sign-in"); await a.disconnect()

    st.status = "removed"; r, out = await run_cli(cli._status); ok(r == 1 and "FOX was removed in BlueChatBox" in out and client.load_state(), "status says it was removed (and changes nothing)")
    st.greetings = {"plain": "你好！"}; cli._configure_hermes = lambda s: None
    args = argparse.Namespace(force=False, base_url=BASE, name="Fox 2", owner="koala")
    r, out = await run_cli(cli._connect, args, answers=["y"])
    ok(r == 0 and "Connecting a new agent" in out and client.load_state()["agent_id"] == "new-1", "connect starts fresh without --force")
    ok([x for x in st.calls if x[0] == "send_message"][-1][1]["content"] == "你好！", "the first hello is in the owner's language")
    st.greetings = None; args.force = True; await run_cli(cli._connect, args, answers=["y"])
    ok([x for x in st.calls if x[0] == "send_message"][-1][1]["content"].startswith("Hi! I'm your Hermes agent"), "without a greeting from BlueChatBox: the English one")
    st.status = "old"; args.force = False; r, out = await run_cli(cli._connect, args); ok("Already connected" in out, "a working connection is left alone")
    st.early = EARLY; st.calls.clear(); a = await up(); await asyncio.sleep(0.5)
    ok(first_look().get("new-chat") == 0, "what the owner wrote before the first start is read, not skipped")
    with contextlib.suppress(Exception): await a.disconnect()

asyncio.run(main()); print(f"All {n} checks passed.")
