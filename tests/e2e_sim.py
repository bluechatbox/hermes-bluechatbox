"""Offline test of e2e.py against a stand-in BlueChatBox server and a simulated owner app.

Run: python tests/e2e_sim.py   (needs bluechatbox-mls and cryptography installed)
"""
import asyncio, base64, hashlib, json, os, sys, tempfile, uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import importlib.util
spec = importlib.util.spec_from_file_location("e2e", Path(__file__).resolve().parents[1] / "e2e.py")
e2e = importlib.util.module_from_spec(spec); spec.loader.exec_module(e2e)
import bcb_mls

AGENT, OWNER, MAIN, SIDE = "agent-uid", "owner-uid", "main-chat", "side-chat"
b64 = lambda b: base64.b64encode(bytes(b)).decode()
unb64 = lambda s: base64.b64decode(s)
ok_count = 0
def ok(cond, label):
    global ok_count
    if not cond:
        print("FAIL:", label); sys.exit(1)
    ok_count += 1; print("ok:", label)

class Server:
    def __init__(self):
        self.devices = {}      # user -> {device: [key packages]}
        self.group = {"on": False, "epoch": 0, "generation": 0, "commits": [], "welcomes": [], "resync": None}
        self.messages = []     # {id, chat_id, seq, content, e2e, e2e_files}
        self.files = {}
        self.titles = {}
    def state(self, chat):
        if getattr(self, "state_fail", False): raise Exception("server unreachable")
        g = self.group
        return {"available": True, "on": g["on"], "group_chat_id": MAIN, "epoch": g["epoch"], "generation": g["generation"]}
    def e2e(self, user, a):
        act, g = a["action"], self.group
        if act == "state": return self.state(a["chat_id"])
        if act == "devices": return {"devices": [{"device_id": d, "unused": len(k)} for d, k in self.devices.get(a["user_id"], {}).items()]}
        if act == "publish_key_packages":
            self.devices.setdefault(user, {}).setdefault(a["device_id"], []).extend(a["packages"]); return {"unused": 0}
        if act == "forget_device": self.devices.get(user, {}).pop(a["device_id"], None); return {}
        if act == "claim_key_package":
            kps = self.devices[a["user_id"]][a["device_id"]]
            if not kps: raise Exception("no key package")
            return {"key_package": kps.pop(0)}
        if act == "welcomes": return {"welcomes": [w for w in g["welcomes"] if w["device_id"] == a["device_id"] and not w.get("acked")]}
        if act == "ack_welcome":
            for w in g["welcomes"]:
                if w["id"] == a["id"]: w["acked"] = True
            return {}
        if act == "epoch":
            r = {"epoch": g["epoch"]}
            if getattr(self, "after_epoch", None):  # the owner's app commits right after we looked
                f, self.after_epoch = self.after_epoch, None; f()
            return r
        if act == "commits_since": return {"commits": [c for c in g["commits"] if c["epoch"] >= a["from_epoch"]]}
        if act == "submit_commit":
            if a["epoch"] != g["epoch"]: raise Exception("mls_epoch_conflict")
            g["commits"].append({"epoch": a["epoch"], "commit": a["commit"]}); g["epoch"] += 1
            for w in a.get("welcomes") or []:
                g["welcomes"].append({"id": str(uuid.uuid4()), "group_chat_id": MAIN, "device_id": w["device_id"], "welcome": w["welcome"], "epoch": a["epoch"]})
            return {"epoch": g["epoch"]}
        if act == "upload_file":
            fid = str(uuid.uuid4()); self.files[fid] = unb64(a["data_base64"]); return {"file_id": fid}
        if act == "file_url": return {"url": "https://x.supabase.co/storage/v1/" + a["file_id"]}
        if act == "resync_pending":
            r = g["resync"]; return {"chats": [r] if r else []}
        if act == "resync_done":
            if g["resync"] and g["resync"]["since"] == a.get("since"): g["resync"] = None; return {"cleared": True}
            return {"cleared": False}
        raise Exception("unknown e2e action " + act)
    def post(self, user, a):
        if not a.get("e2e"): self.__dict__.setdefault("plain_seen", []).append(str(a.get("content")))  # every plain request
        if self.group["on"] and not a.get("e2e"): raise Exception("This chat is end-to-end encrypted")
        m = {"id": str(uuid.uuid4()), "chat_id": a["chat_id"], "seq": len(self.messages) + 1, "user": user,
             "content": "🔒 Encrypted message" if a.get("e2e") else a.get("content"), "e2e": a.get("e2e"),
             "e2e_files": (a.get("e2e") or {}).get("files") or []}
        self.messages.append(m); return {"message": {"id": m["id"], "seq": m["seq"]}}

class FakeClient:
    def __init__(self, srv):
        self.srv, self.e2e = srv, None
        payload = base64.urlsafe_b64encode(json.dumps({"sub": AGENT}).encode()).decode().rstrip("=")
        self.token = f"x.{payload}.y"
    async def _access_token(self, force=False): return self.token
    async def call(self, name, args=None, timeout=60.0):
        if self.e2e is not None: return await self.e2e.call(name, args or {}, timeout)
        return await self.call_raw(name, args, timeout)
    async def call_raw(self, name, args=None, timeout=60.0):
        args = dict(args or {}); s = self.srv
        if name == "e2e": return s.e2e(AGENT, args)
        if name == "send_message": return s.post(AGENT, args)
        if name == "edit_message":
            m = next(x for x in s.messages if x["id"] == args["message_id"])
            if s.group["on"] and not args.get("e2e"): raise Exception("With e2e")
            m["e2e"] = args.get("e2e"); m["content"] = "🔒 Encrypted message" if args.get("e2e") else args.get("content"); return {"edited": True}
        if name == "read_messages": return {"messages": [dict(m) for m in s.messages if m["chat_id"] == args["chat_id"]]}
        if name == "set_chat_title":
            if s.group["on"] and not args.get("title_e2e"): raise Exception("its title must be too")
            s.titles[args["chat_id"]] = args.get("title_e2e") or args.get("title"); return {"chat_id": args["chat_id"]}
        if name == "list_owner_chats":
            t = s.titles.get(SIDE)
            return {"chats": [{"chat_id": SIDE, "is_main": False, **({"title": "", "title_e2e": t} if isinstance(t, dict) else {"title": t or ""})}]}
        raise Exception("unknown tool " + name)

class OwnerApp:
    """The owner's phone: its own device in the group."""
    def __init__(self, srv):
        self.srv, self.dev_id = srv, "phone"
        self.d = bcb_mls.Device(f"{OWNER}/{self.dev_id}".encode())
        srv.devices.setdefault(OWNER, {})[self.dev_id] = [b64(self.d.key_package()) for _ in range(5)]
    def turn_on(self):
        g = self.srv.group
        if g["epoch"] > 0:
            g.update(epoch=0, commits=[], welcomes=[], generation=g["generation"] + 1)
            self.d = bcb_mls.Device(f"{OWNER}/{self.dev_id}".encode())
        g["on"] = True; g["resync"] = {"chat_id": MAIN, "on": True, "since": str(uuid.uuid4())}
        self.d.create_group(MAIN.encode())
        adds = []
        for dev, kps in self.srv.devices.get(AGENT, {}).items():
            adds.append((dev, unb64(kps.pop(0))))
        c = self.d.change_members(MAIN.encode(), [k for _, k in adds], [])
        self.srv.e2e(OWNER, {"action": "submit_commit", "epoch": 0, "commit": b64(c.commit),
            "welcomes": [{"device_id": d, "welcome": b64(c.welcome)} for d, _ in adds]})
        self.d.apply_pending_commit(MAIN.encode())
    def turn_off(self):
        g = self.srv.group; g["on"] = False; g["resync"] = {"chat_id": MAIN, "on": False, "since": str(uuid.uuid4())}
    def catch_up(self):
        g = self.srv.group; gid = MAIN.encode()
        for c in g["commits"]:
            if c["epoch"] == self.d.epoch(gid): self.d.process(gid, unb64(c["commit"]))
    def send(self, chat, text, **extra):
        self.catch_up(); gid = MAIN.encode()
        msg = b64(self.d.encrypt(gid, json.dumps({"chat_id": chat, "text": text, **extra}).encode()))
        return self.srv.post(OWNER, {"chat_id": chat, "e2e": {"v": 2, "epoch": self.d.epoch(gid), "msg": msg, **({"files": extra.get("_files")} if extra.get("_files") else {})}})
    def read(self, m):
        self.catch_up(); r = self.d.process(MAIN.encode(), unb64(m["e2e"]["msg"])); return json.loads(bytes(r.plaintext))

async def main():
    tmp = Path(tempfile.mkdtemp())
    srv = Server(); owner = OwnerApp(srv); c = FakeClient(srv)
    state = {"owner_chat_id": MAIN, "owner_user_id": OWNER}
    e = e2e.E2e(c, state, tmp / "e2e", lambda s: None); c.e2e = e
    ok(await e.start(), "starts when the owner's account has the feature")
    ok(len(srv.devices[AGENT]) == 1 and len(next(iter(srv.devices[AGENT].values()))) >= 20, "registers one device with key packages")
    ok(state.get("e2e_device"), "remembers its device id")
    r = await c.call("send_message", {"chat_id": MAIN, "content": "plain hello"})
    ok(srv.messages[-1]["content"] == "plain hello" and not srv.messages[-1]["e2e"], "sends plain while encryption is off")

    owner.turn_on()
    ok(await e.prepare_resync(), "joins the owner's new group from the welcome")
    pend = await e.resync_pending(); ok(len(pend) == 1, "sees the switch mark")
    ok(await e.resync_done(MAIN, pend[0]["since"]), "clears the mark")

    owner.send(MAIN, "secret from owner")
    r = await c.call("read_messages", {"chat_id": MAIN})
    ok(r["messages"][-1]["content"] == "secret from owner", "decrypts the owner's message")

    r = await c.call("send_message", {"chat_id": MAIN, "content": "secret reply", "buttons": [{"label": "Yes", "reply": "yes"}]})
    m = srv.messages[-1]
    ok(m["e2e"] and m["content"] == "🔒 Encrypted message", "the server only sees the placeholder")
    ok(m["e2e"].get("buttons_meta") == {"count": 1}, "buttons count in the clear, labels inside")
    body = owner.read(m); ok(body["text"] == "secret reply" and body["buttons"][0]["label"] == "Yes", "the owner decrypts the agent's reply")

    await c.call("edit_message", {"message_id": m["id"], "content": "secret reply (edited)", "task": {"id": "t1", "status": "done"}})
    body = owner.read(m); ok(body["text"] == "secret reply (edited)" and body["task"]["status"] == "done", "edits are encrypted, task inside")

    # files out
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + (40).to_bytes(4, "big") + (30).to_bytes(4, "big") + b"rest"
    await c.call("send_file", {"chat_id": MAIN, "data_base64": b64(png), "filename": "pic.png", "caption": "a pic"})
    m = srv.messages[-1]; body = owner.read(m); a = body["attachments"][0]
    ok(m["e2e_files"] == [a["id"]] and a["width"] == 40 and a["height"] == 30, "file sent encrypted, with size and dimensions")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    ok(AESGCM(unb64(a["key"])).decrypt(unb64(a["nonce"]), srv.files[a["id"]], None) == png, "the owner can open the file")

    # files in
    key, nonce = os.urandom(32), os.urandom(12); data = b"hello file"
    sealed = AESGCM(key).encrypt(nonce, data, None); fid = "f-in"; srv.files[fid] = sealed
    att = {"id": fid, "kind": "file", "name": "notes.txt", "mime": "text/plain", "size": len(data), "key": b64(key), "nonce": b64(nonce), "sha256": b64(hashlib.sha256(sealed).digest())}
    owner.send(MAIN, "", attachments=[att], _files=[fid])
    r = await c.call("read_messages", {"chat_id": MAIN}); content = r["messages"][-1]["content"]
    ok("[file:notes.txt|10|text/plain](https://bluechatbox.com/e2e-file/" in content, "an incoming file becomes the usual token")
    url = content[content.index("(") + 1: content.index(")")]
    body = {"data": sealed, "length": None, "read": 0}
    class Resp:
        status_code = 200
        @property
        def headers(self): return {"content-length": str(body["length"] if body["length"] is not None else len(body["data"]))}
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def aiter_bytes(self):
            d = body["data"]
            for i in range(0, len(d), 65536):
                body["read"] = i + 65536; yield d[i:i + 65536]
    http_calls = []
    class FakeHttp:
        def __init__(self, *a, **k): http_calls.append(k)
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        def stream(self, method, u): return Resp()
    e2e._NET["client"] = FakeHttp  # stand-in for Hermes's SSRF-safe client
    try:
        got = await e.file_for(url, 10_000_000)
        ok(got["bytes"] == data, "the incoming file is fetched and decrypted")
        # oversized: 3 MB under a 1 MB limit, claiming 100 bytes; the read stops early
        body.update(data=os.urandom(3 * 1024 * 1024), length=100, read=0)
        try:
            await e.file_for(url, 1024 * 1024); ok(False, "an oversized download is refused")
        except Exception as x:
            ok("too large" in str(x) and body["read"] < 2 * 1024 * 1024, "an oversized download is cut off without reading it all")
        body.update(length=5 * 1024 * 1024, read=0)
        try:
            await e.file_for(url, 1024 * 1024); ok(False, "a too-large Content-Length is refused")
        except Exception as x:
            ok("too large" in str(x) and body["read"] == 0, "a too-large Content-Length is refused before reading")
        body.update(data=sealed, length=None)
    finally:
        pass
    ok(http_calls and all(k.get("follow_redirects") is False for k in http_calls), "storage links: fetched with no redirects")
    # a file sent by link goes through the safe client; bad links never get that far
    n_calls, n_msgs = len(http_calls), len(srv.messages)
    body.update(data=b"hello from a link", length=None)
    await c.call("send_file", {"chat_id": MAIN, "url": "https://example.org/hello.txt"})
    ok(len(http_calls) == n_calls + 1 and http_calls[-1].get("max_redirects") == 3 and srv.messages[-1]["e2e"] and owner.read(srv.messages[-1])["attachments"], "a file by link: fetched through the safe client (3 checked redirects), sent encrypted")
    for bad, what in [("http://example.org/a", "plain http"), ("https://u:p@example.org/a", "a user name in the link"), ("https://example.org:8443/a", "a non-standard port")]:
        try:
            await c.call("send_file", {"chat_id": MAIN, "url": bad}); ok(False, what)
        except Exception:
            ok(len(http_calls) == n_calls + 1 and len(srv.messages) == n_msgs + 1, f"refused before any request: {what}")
    body.update(data=sealed, length=None)
    stray = dict(att, id="not-tied"); owner.send(MAIN, "", attachments=[stray], _files=[])
    r = await c.call("read_messages", {"chat_id": MAIN})
    ok("e2e-file" not in r["messages"][-1]["content"], "a file the server didn't tie to the message is ignored")

    # titles
    await c.call("set_chat_title", {"chat_id": SIDE, "title": "Japan trip"})
    ok(isinstance(srv.titles[SIDE], dict), "side-chat title sent encrypted while on")
    r = await c.call("list_owner_chats", {})
    ok(r["chats"][0]["title"] == "Japan trip", "titles come back decrypted")

    # a new agent install can't read old messages; a restart can
    e.release()
    e2 = e2e.E2e(c, state, tmp / "e2e", lambda s: None); c.e2e = e2
    ok(await e2.start(), "restarts from its saved state")
    owner.send(MAIN, "after restart")
    r = await c.call("read_messages", {"chat_id": MAIN})
    ok(r["messages"][-1]["content"] == "after restart", "decrypts after a restart")

    # off: plain again; on again: a new generation
    owner.turn_off()
    await e2.prepare_resync()
    await c.call("send_message", {"chat_id": MAIN, "content": "plain again"})
    ok(srv.messages[-1]["content"] == "plain again", "plain again after the owner turns it off")
    owner.turn_on()
    ok(await e2.prepare_resync(), "joins the restarted group (new generation)")
    await c.call("send_message", {"chat_id": MAIN, "content": "encrypted again"})
    ok(owner.read(srv.messages[-1])["text"] == "encrypted again", "encrypts for the new group")

    # race: right after the switch the agent finds no group and starts its own, while the owner's app
    # creates the real one and adds the agent (its commit lands first)
    owner.turn_off(); await e2.prepare_resync()
    g = srv.group; g.update(on=True, epoch=0, commits=[], welcomes=[], generation=g["generation"] + 1)
    def owner_wins():
        owner.d = bcb_mls.Device(f"{OWNER}/{owner.dev_id}".encode())
        owner.d.create_group(MAIN.encode())
        dev = next(iter(srv.devices[AGENT]))
        cm = owner.d.change_members(MAIN.encode(), [unb64(srv.devices[AGENT][dev].pop(0))], [])
        srv.e2e(OWNER, {"action": "submit_commit", "epoch": 0, "commit": b64(cm.commit), "welcomes": [{"device_id": dev, "welcome": b64(cm.welcome)}]})
        owner.d.apply_pending_commit(MAIN.encode())
    srv.after_epoch = owner_wins
    await e2.prepare_resync()
    owner.send(MAIN, "after the race")
    r = await c.call("read_messages", {"chat_id": MAIN})
    ok(r["messages"][-1]["content"] == "after the race", "drops its own group and joins the owner's (race after the switch)")
    await c.call("send_message", {"chat_id": MAIN, "content": "reply after race"})
    ok(owner.read(srv.messages[-1])["text"] == "reply after race", "the owner reads its reply after the race")

    # fail closed: the server can't say whether a chat is encrypted
    n = len(srv.messages); e2._states.clear(); srv.state_fail = True
    try:
        await c.call("send_message", {"chat_id": MAIN, "content": "should not go plain"}); ok(False, "last known on: refused")
    except Exception:
        ok(len(srv.messages) == n, "state unreachable, last known on: the send fails and nothing goes out")
    try:
        await c.call("edit_message", {"message_id": srv.messages[-1]["id"], "content": "nope"}); ok(False, "edit refused")
    except Exception:
        ok(srv.messages[-1]["content"] == "🔒 Encrypted message", "state unreachable, last known on: the edit fails too")
    try:
        await c.call("send_message", {"chat_id": "never-seen", "content": "x"}); ok(False, "never seen: refused")
    except Exception as x:
        ok("Couldn't check" in str(x) and len(srv.messages) == n, "state unreachable, never seen: refused, nothing sent")
    srv.state_fail = False
    ok((e2._st.get("on") or {}).get(MAIN) is True, "the last confirmed state is saved")

    # right after the owner switches on (ClawScan on 0.7.3): no cached "off" lets a message go out plain,
    # and an old "off" is never leave to send plain when the server can't be asked
    srv.group["on"] = False
    await c.call("send_message", {"chat_id": MAIN, "content": "plain while off (stale)"})
    ok(srv.messages[-1]["content"] == "plain while off (stale)", "off: plain")
    srv.group["on"] = True  # switched on; no event yet
    await c.call("send_message", {"chat_id": MAIN, "content": "secret right after on"})
    ok(srv.messages[-1]["e2e"] and "secret right after on" not in srv.plain_seen, "switched on seconds ago: sent encrypted, no plain request reached the server")
    srv.group["on"] = False
    await c.call("send_message", {"chat_id": MAIN, "content": "plain again (stale)"})
    srv.state_fail = True
    try:
        await c.call("send_message", {"chat_id": MAIN, "content": "secret, silent, last off"}); ok(False, "last off: refused")
    except Exception as x:
        ok("Couldn't check" in str(x) and "secret, silent, last off" not in srv.plain_seen, "server silent, last seen off: refused, nothing sent")
    srv.state_fail = False; srv.group["on"] = True
    await c.call("send_message", {"chat_id": MAIN, "content": "encrypted again (stale)"})

    # lock: a second process doesn't take the state; until it can, the guard refuses encrypted sends
    lockp = tmp / "e2e" / "lock"; old_lock = lockp.read_text() if lockp.exists() else None
    e3 = e2e.E2e(c, state, tmp / "e2e", lambda s: None); e3.retry_s = 0.05
    readied = []; e3.on_ready = lambda: readied.append(1)
    lockp.write_text(str(os.getppid()))
    c.e2e = e3
    ok(not await e3.start() and not e3.active, "a second process doesn't touch the encryption state")
    n = len(srv.messages)
    try:
        await c.call("send_message", {"chat_id": MAIN, "content": "secret before ready"}); ok(False, "not ready: refused")
    except Exception as x:
        ok("isn't ready" in str(x) and len(srv.messages) == n, "encrypted chat, not ready: refused, nothing sent")
    try:
        await c.call("edit_message", {"message_id": srv.messages[-1]["id"], "content": "secret edit"}); ok(False, "edit refused")
    except Exception as x:
        ok("isn't ready" in str(x) and srv.messages[-1]["content"] == "🔒 Encrypted message", "same for an edit")
    srv.state_fail = True; e3._states.clear(); e3._known_on.clear()
    try:
        await c.call("send_message", {"chat_id": MAIN, "content": "x"}); ok(False, "saved on: refused")
    except Exception as x:
        ok("isn't ready" in str(x) and len(srv.messages) == n, "not ready, server silent: the saved state (on) still refuses it")
    try:
        await c.call("send_message", {"chat_id": "never-seen", "content": "x"}); ok(False, "never seen: refused")
    except Exception as x:
        ok("Couldn't check" in str(x) and len(srv.messages) == n, "not ready, server silent, chat never seen: refused")
    srv.state_fail = False
    srv.group["on"] = False; e3._states.clear()
    await c.call("send_message", {"chat_id": MAIN, "content": "plain while off"})
    ok(srv.messages[-1]["content"] == "plain while off", "a chat that's not encrypted still works while not ready")
    srv.group["on"] = True; e3._states.clear()
    if old_lock is None: lockp.unlink()
    else: lockp.write_text(old_lock)
    for _ in range(60):
        if e3.active: break
        await asyncio.sleep(0.05)
    ok(e3.active and readied, "becomes ready by itself once it can, and tells the adapter")
    await c.call("send_message", {"chat_id": MAIN, "content": "encrypted once ready"})
    ok(srv.messages[-1]["e2e"] and owner.read(srv.messages[-1])["text"] == "encrypted once ready", "then sends encrypted")
    e3.release()
    print(f"\nAll {ok_count} checks passed.")

asyncio.run(main())
