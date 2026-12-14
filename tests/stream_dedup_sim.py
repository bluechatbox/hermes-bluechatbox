"""Offline test: a streamed reply is never posted twice when Hermes can't confirm the final edit.

Run with Hermes's Python and its source on the path, e.g.
  PYTHONPATH=~/.hermes/hermes-agent python tests/stream_dedup_sim.py
"""
import asyncio, importlib.util, sys, types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
pkg = types.ModuleType("bcbplug"); pkg.__path__ = [str(ROOT)]; sys.modules["bcbplug"] = pkg
spec = importlib.util.spec_from_file_location("bcbplug.adapter", ROOT / "adapter.py")
adapter = importlib.util.module_from_spec(spec); sys.modules["bcbplug.adapter"] = adapter; spec.loader.exec_module(adapter)
from gateway.config import PlatformConfig

n = 0
def ok(cond, label):
    global n
    if not cond:
        print("FAIL:", label); sys.exit(1)
    n += 1; print("ok:", label)

class Client:
    def __init__(self):
        self.msgs, self.calls, self.edit_delay, self.edit_error, self.seq = {}, [], 0.0, None, 0
    async def call(self, name, args, timeout=60.0):
        self.calls.append((name, dict(args)))
        if name == "send_message":
            self.seq += 1; mid = f"m{self.seq}"; self.msgs[mid] = args["content"]; return {"message": {"id": mid}}
        if name == "edit_message":
            if self.edit_delay: await asyncio.sleep(self.edit_delay)
            if self.edit_error: raise adapter.BcbError(self.edit_error)
            self.msgs[args["message_id"]] = args["content"]; return {"ok": True}
        if name == "delete_message":
            self.msgs.pop(args["message_id"], None); return {"ok": True}
        return {}
    def sends(self): return [a for c, a in self.calls if c == "send_message"]

class _P(str):
    @property
    def value(self): return str(self)
adapter.Platform = _P  # the plugin's platform is registered at load time in Hermes; not here

def make():
    a = adapter.BlueChatBoxAdapter(PlatformConfig())
    a._client = Client()
    a._target = lambda cid: cid
    a.stop_typing = lambda *x, **k: asyncio.sleep(0)
    a._stopped_in = lambda cid: False
    async def rt(c, r): return None
    a._reply_target = rt
    return a

FULL = "Saturn is the easy evening target.\n\nHere's the photo:"

async def main():
    adapter.EDIT_RETRY_DELAYS = (0.05, 0.1)
    # 1. Slow server: the final edit outlives Hermes's 5 s wait (shortened here), then Hermes sends again.
    a = make(); c = a._client
    r = await a.send("chat", "Saturn is ▉", metadata={"expect_edits": True}); mid = r.message_id
    c.edit_delay = 0.5
    try:
        await asyncio.wait_for(a.edit_message("chat", mid, FULL, finalize=True), timeout=0.1)
    except asyncio.TimeoutError:
        pass
    r2 = await a.send("chat", FULL)
    ok(r2.success and r2.message_id == mid, "slow final edit: Hermes's resend lands on the streamed message")
    ok(len(c.sends()) == 1, "slow final edit: nothing posted twice")
    ok(c.msgs[mid] == FULL, "slow final edit: the streamed message shows the whole reply")

    # 2. The final edit never happened (stream cancelled before it): the resend finishes it in place.
    a = make(); c = a._client
    mid = (await a.send("chat", "Saturn is the easy", metadata={"expect_edits": True})).message_id
    r2 = await a.send("chat", FULL)
    ok(r2.message_id == mid and len(c.sends()) == 1 and c.msgs[mid] == FULL, "no final edit: finished in place")
    ok(any(cl == "edit_message" and ar.get("streaming_done") for cl, ar in c.calls), "no final edit: marked done")

    # 3. The final edit worked but Hermes couldn't tell: the same text isn't posted again.
    a = make(); c = a._client
    mid = (await a.send("chat", "Saturn", metadata={"expect_edits": True})).message_id
    await a.edit_message("chat", mid, FULL, finalize=True)
    r2 = await a.send("chat", FULL)
    ok(r2.message_id == mid and len(c.sends()) == 1, "final edit done: same text not posted again")

    # 4. A brief 503 on the final edit is retried.
    a = make(); c = a._client
    mid = (await a.send("chat", "Saturn", metadata={"expect_edits": True})).message_id
    c.edit_error = "BlueChatBox edit_message failed (503): upstream request timeout"
    async def heal():
        await asyncio.sleep(0.07); c.edit_error = None
    asyncio.ensure_future(heal())
    r = await a.edit_message("chat", mid, FULL, finalize=True)
    ok(r.success and c.msgs[mid] == FULL, "503 on final edit: retried and shown")

    # 5. A failed streaming frame is skipped, not reported (Hermes would post the rest anew).
    a = make(); c = a._client
    mid = (await a.send("chat", "Saturn", metadata={"expect_edits": True})).message_id
    c.edit_error = "canceling statement due to statement timeout"
    a._last_edit.clear()
    r = await a.edit_message("chat", mid, "Saturn is the", finalize=False)
    ok(r.success, "failed streaming frame: skipped")
    c.edit_error = None

    # 6. A different reply, or one after something else was posted, is a new message.
    a = make(); c = a._client
    mid = (await a.send("chat", "Saturn", metadata={"expect_edits": True})).message_id
    r2 = await a.send("chat", "Something else entirely")
    ok(r2.message_id != mid and len(c.sends()) == 2, "different text: posted as a new message")
    a = make(); c = a._client
    mid = (await a.send("chat", "Saturn", metadata={"expect_edits": True})).message_id
    await a.send("chat", "Another message")
    r3 = await a.send("chat", FULL)
    ok(r3.message_id != mid and len(c.sends()) == 3, "after another message: posted anew")

    # 7. Another chat's stream doesn't swallow this chat's reply.
    a = make(); c = a._client
    await a.send("chatA", "Saturn", metadata={"expect_edits": True})
    r = await a.send("chatB", FULL)
    ok(len(c.sends()) == 2, "other chat: posted")

    # 8. Edits that fail for good: the resend posts the reply.
    a = make(); c = a._client
    mid = (await a.send("chat", "Saturn", metadata={"expect_edits": True})).message_id
    c.edit_error = "message not found"
    r2 = await a.send("chat", FULL)
    ok(r2.message_id != mid and len(c.sends()) == 2, "edit impossible: reply posted anew")

    # 9. Slow first frame: Hermes gave up on the stream while it was still being sent.
    a = make(); c = a._client
    orig = c.call
    async def slow_send(name, args, timeout=60.0):
        if name == "send_message" and args.get("streaming"):
            await asyncio.sleep(0.3)
        return await orig(name, args, timeout)
    c.call = slow_send
    try:
        await asyncio.wait_for(a.send("chat", "Earth, a single", metadata={"expect_edits": True}), timeout=0.1)
    except asyncio.TimeoutError:
        pass
    r2 = await a.send("chat", "Earth, a single pixel of light.")
    ok(len(c.sends()) == 1 and r2.message_id == "m1" and c.msgs["m1"] == "Earth, a single pixel of light.",
       "slow first frame: the reply finishes the streamed message")

    # 10. A cut-off start that was never edited is taken away when the real reply comes.
    a = make(); c = a._client
    await a.send("chat", "This", metadata={"expect_edits": True})
    await a.send("chat", "Here's NASA's Apollo 11 bootprint photo.")
    ok("m1" not in c.msgs and c.msgs.get("m2"), "stranded fragment: removed, reply posted")
    # ...but not a short message that looks whole, nor one that was streamed properly.
    a = make(); c = a._client
    await a.send("chat", "Done.", metadata={"expect_edits": True})
    await a.send("chat", "Anything else?")
    ok("m1" in c.msgs, "whole-looking short message: kept")
    a = make(); c = a._client
    mid = (await a.send("chat", "Let me", metadata={"expect_edits": True})).message_id
    await a.edit_message("chat", mid, "Let me fetch it", finalize=True)
    await a.send("chat", "Here it is.")
    ok("m1" in c.msgs and c.msgs["m1"] == "Let me fetch it", "edited interim message: kept")

    print(f"all {n} passed")

asyncio.run(main())
