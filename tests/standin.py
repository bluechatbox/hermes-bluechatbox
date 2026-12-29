"""A stand-in BlueChatBox for removed_sim.py: `st.mode` says how it treats this agent, `st.status` what a refused call is
told: "removed", "once" (removed, but only the first time), "busy" or "old" (today's plain refusal)."""
import json, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

# What the owner wrote before the agent started for the first time (st.early).
EARLY = [{"id": "early", "chat_id": "new-chat", "seq": 2, "content": "hi", "sender": {"user_id": "o", "name": "Koala"}}]
st = SimpleNamespace(early=[], mode="ok", status="old", greetings=None, calls=[], signups=0)
SAYS = {"removed": "agent_removed: this account no longer exists on BlueChatBox.", "busy": "BlueChatBox couldn't check your sign-in just now. Try again in a moment.",
        "old": "Connect through OAuth (app sign-in tokens aren't accepted), or use an AI-agent account from /agent/identity"}


def says():
    if st.status != "once": return st.status
    st.status = "old"; return "removed"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def j(self, code, o):
        b = json.dumps(o).encode()
        self.send_response(code); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(b)))
        self.end_headers(); self.wfile.write(b)

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        if self.path == "/agent/identity":
            st.signups += 1; st.mode = "ok"
            return self.j(200, {"agent_id": f"new-{st.signups}", "name": b["name"], "credentials": {"access_token": "t2", "refresh_token": "r2", "expires_in": 3600}, "claim": {"code": "c", "claim_uri": "u"}})
        if self.path == "/agent/token":
            if st.mode == "ok": return self.j(200, {"access_token": "t", "refresh_token": "r", "expires_in": 3600})
            s = says()
            if s == "busy" or st.mode == "down": return self.j(503, {"error": "temporarily_unavailable"})
            return self.j(400, {"error": "agent_removed" if s == "removed" and b.get("user_id") else "invalid_grant"})
        if st.mode == "down": return self.j(502, {})
        n = b["params"]["name"]; st.calls.append((n, b["params"]["arguments"]))
        if st.mode == "refused": return self.j(200, {"jsonrpc": "2.0", "id": b["id"], "result": {"isError": True, "content": [{"type": "text", "text": SAYS[says()]}]}})
        if n == "wait_for_messages": time.sleep(0.05)
        out = {"whoami": {"user_id": "a", "name": "Fox", "claimed": True, "owner": {"user_id": "o", "name": "Koala"}, "features": {}},
               "wait_for_messages": {"messages": [m for m in st.early if m["seq"] > (b["params"]["arguments"].get("after_seq_by_chat") or {}).get(m["chat_id"], 0)]}, "e2e": {"available": False}, "send_message": {"message": {"id": "m"}},
               "open_owner_dm": {"chat_id": "new-chat", **({"greetings": st.greetings} if st.greetings else {})}}.get(n, {})
        self.j(200, {"jsonrpc": "2.0", "id": b["id"], "result": {"structuredContent": out}})


_s = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=_s.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{_s.server_address[1]}"


def first_look():
    """Where the plugin starts reading."""
    return next((a["after_seq_by_chat"] for n, a in st.calls if n == "wait_for_messages" and "after_seq_by_chat" in a), {})


def state(aid="old", **kw):
    return {"base_url": BASE, "agent_id": aid, "agent_name": "FOX", "access_token": "t", "refresh_token": "r", "access_expires_at": time.time() + 3600,
            "owner_chat_id": "chat", "owner_user_id": "o", "owner_name": "Koala", "cursor": {"chat": 1}, **kw}
