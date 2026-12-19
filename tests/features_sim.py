"""Offline test: groups (who gets answered, what goes to the owner, which tools others can use) and
scheduled jobs (the app's list, pause / resume / delete).

Run with Hermes's Python and its source on the path, e.g.
  PYTHONPATH=~/.hermes/hermes-agent python tests/features_sim.py
"""
import asyncio, importlib.util, json, sys, tempfile, types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
pkg = types.ModuleType("bcbplug"); pkg.__path__ = [str(ROOT)]; sys.modules["bcbplug"] = pkg
spec = importlib.util.spec_from_file_location("bcbplug.adapter", ROOT / "adapter.py")
mod = importlib.util.module_from_spec(spec); sys.modules["bcbplug.adapter"] = mod; spec.loader.exec_module(mod)
adapter = sys.modules["bcbplug.adapter"]; groups = sys.modules["bcbplug.groups"]
from gateway.config import PlatformConfig

n = 0
def ok(cond, label):
    global n
    if not cond:
        print("FAIL:", label); sys.exit(1)
    n += 1; print("ok:", label)

class _P(str):
    @property
    def value(self): return str(self)
adapter.Platform = _P

OWNER, ME, GUEST, GROUP, MAIN = "owner-1", "agent-1", "guest-1", "group-1", "main-1"

class Client:
    e2e = None
    def __init__(self): self.calls = []; self.seq = 0
    async def call(self, name, args, timeout=60.0):
        self.calls.append((name, dict(args)))
        if name == "send_message":
            self.seq += 1; return {"message": {"id": f"m{self.seq}"}}
        if name == "read_messages":
            return {"messages": []}
        return {}
    def named(self, name): return [a for c, a in self.calls if c == name]

def make():
    a = adapter.BlueChatBoxAdapter(PlatformConfig())
    a._client = Client()
    a._state = {"owner_user_id": OWNER, "owner_chat_id": MAIN, "owner_name": "Ann"}
    a._me = {"user_id": ME, "username": "a_marmot", "name": "Hermes"}
    a._save = lambda s: None
    a.events = []
    async def handle(ev): a.events.append(ev)
    a.handle_message = handle
    return a

def msg(text, sender=GUEST, name="Bob", **kw):
    m = {"id": f"x{len(text)}{sender}{text[:3]}", "chat_id": GROUP, "seq": 1, "chat_kind": "group", "content": text,
         "sender": {"user_id": sender, "name": name, "username": name.lower()}, "created_at": "2026-12-17T10:00:00Z"}
    m.update(kw); return m

resolved = []
class Gate:
    @staticmethod
    def resolve_gateway_approval(session_key, choice, resolve_all=False, reason=None, request_id=None):
        resolved.append((session_key, choice, request_id)); return 1
sys.modules["approval.gate"] = types.ModuleType("approval.gate")
sys.modules["approval.gate"].resolve_gateway_approval = Gate.resolve_gateway_approval

async def main():
    # --- groups: who gets an answer ------------------------------------------------------------
    a = make()
    await a._on_message(msg("Anyone for dinner Friday?"))
    ok(not a.events and a._groups[GROUP]["background"], "a group message not for the agent is kept as background")
    ok(GROUP in a.config.extra.get("group_allowed_chats", []), "the group is admitted by chat for Hermes")
    await a._on_message(msg("@a_marmot what's a mild Thai dish?"))
    ev = a.events[-1]
    ok(ev.source.chat_type == "group" and ev.source.user_id == GUEST, "an @mention is answered, as the sender, in the group")
    ok("Anyone for dinner Friday?" in ev.text and "not to you" in ev.text, "the background comes with it, marked as not to the agent")
    ok(groups.RULES in ev.text, "the group rules come with a person's first turn")
    ok(getattr(ev, "allow_gateway_control", True) is False, "someone else's message runs no Hermes commands")
    await a._on_message(msg("Hermes, and a dessert?"))
    ok(len(a.events) == 2 and groups.RULES not in a.events[-1].text, "the agent's name counts; the rules aren't repeated")
    bot = msg("Hermes is great", sender="bot-2", name="OtherBot"); bot["sender"]["is_agent"] = True
    await a._on_message(bot)
    ok(len(a.events) == 2, "another AI agent's message is never answered")
    r = await a.send(GROUP, "Pad see ew.", reply_to="q1")
    sent = a._client.named("send_message")[-1]
    ok(sent["chat_id"] == GROUP and sent.get("reply_to") == "q1", "the reply goes to the group, quoting the question")
    await a._on_message(msg("thanks", reply_to=r.message_id))
    ok(len(a.events) == 3, "a reply to the agent's message counts as addressed")
    await a._on_message(msg("/model gpt"))
    ok(len(a.events) == 3, "someone else's slash command isn't run (and isn't addressed)")
    await a._on_message(msg("/discard"))
    ok(len(a.events) == 4 and a.events[-1].text == "/discard" and getattr(a.events[-1], "allow_gateway_control", True),
       "/discard (Hermes's own ask after a restart) works for the person's own conversation")
    await a._on_message(msg("/status", sender=OWNER, name="Ann"))
    ok(len(a.events) == 5 and a.events[-1].text == "/status", "the owner's commands work in a group")
    await a._on_message(msg("@a_marmot hi", your_person_instructions="Be brief with Bob."))
    ok("Be brief with Bob." in a.events[-1].text, "the owner's private instructions for the group are passed on")
    ok(a._target(GROUP) == GROUP and a._target("elsewhere") == MAIN, "sends reach a known group; unknown chats go to the main chat")
    info = await a.get_chat_info(GROUP)
    ok(info["type"] == "group", "chat info says group")

    # --- groups: the tool hook ---------------------------------------------------------------------
    env = {}
    groups._session = lambda k: env.get(k, "")
    groups._session_key = lambda: "sk-1"
    groups._approvals_bypassed = lambda: False
    groups.set_owner_lookup(lambda: OWNER)
    ok(groups.pre_tool_call("terminal", {"command": "ls"}) is None, "outside BlueChatBox the hook does nothing")
    env.update(HERMES_SESSION_PLATFORM="bluechatbox", HERMES_SESSION_CHAT_TYPE="dm", HERMES_SESSION_USER_ID=OWNER)
    ok(groups.pre_tool_call("terminal", {"command": "ls"}) is None, "the owner's own chats: nothing changes")
    env.update(HERMES_SESSION_CHAT_TYPE="group", HERMES_SESSION_CHAT_ID=GROUP)
    ok(groups.pre_tool_call("terminal", {"command": "ls"}) is None, "the owner's turn in a group: nothing changes")
    env.update(HERMES_SESSION_USER_ID=GUEST, HERMES_SESSION_USER_NAME="Bob")
    d = groups.pre_tool_call("read_file", {"path": "/etc/hosts"})
    ok(d and d["action"] == "block", "someone else: reading files is blocked")
    for t in ("memory", "session_search", "cronjob", "search_files", "browser_vault", "delegate_task", "my_mcp_list_docs"):
        ok(groups.pre_tool_call(t, {})["action"] == "block", f"someone else: {t} is blocked")
    ok(groups.pre_tool_call("bluechatbox_react", {"emoji": "👍"}) is None, "someone else: a reaction needs no approval")
    d = groups.pre_tool_call("terminal", {"command": "echo hi"})
    ok(d["action"] == "approve" and "Bob asked" in d["message"], "someone else: a command goes to approval")
    ok(d["rule_key"].startswith("bluechatbox_guest:terminal:") and d["rule_key"] != groups.pre_tool_call("terminal", {"command": "echo hi"})["rule_key"],
       "each approval has its own rule key (never a standing approval)")
    env["HERMES_SESSION_USER_ID"] = ""
    ok(groups.pre_tool_call("terminal", {"command": "ls"})["action"] == "approve", "nobody known behind a turn counts as someone else")
    env["HERMES_SESSION_USER_ID"] = GUEST
    groups._approvals_bypassed = lambda: True
    ok(groups.pre_tool_call("terminal", {"command": "ls"})["action"] == "block", "approvals off in Hermes: someone else's command is blocked")
    groups._approvals_bypassed = lambda: False

    # --- groups: Hermes's approval card in the group; Hermes decides -----------------------------------
    taps = []
    def card(session_key, choice, request_id, actor_id=None, admin_ids=(), extra=None, admitted=True):
        taps.append((session_key, choice, request_id, actor_id)); return 1
    refusals = {}
    def refusal(session_key, actor_id, admin_ids=(), request_id=None, extra=None, choice=None, admitted=True):
        return refusals.get(actor_id)
    sys.modules["approval.gate"].resolve_gateway_approval_card = card
    import gateway.approval_actor as actor
    real_refusal = actor.approval_refusal
    actor.approval_refusal = refusal
    groups._TURNS["sk-1"] = {"user_id": GUEST, "name": "Bob", "at": 0}
    a._group(GROUP)
    ok(a.config.extra.get("group_allow_admin_from") == [OWNER], "groups: only the owner may answer Hermes's prompts (Hermes's own setting)")
    from gateway.platforms.base import ExecApprovalPrompt
    before = len(a._client.named("send_message"))
    r = await a._send_exec_approval_prompt(ExecApprovalPrompt(
        chat_id=GROUP, session_key="sk-1", text="Approve terminal: echo hi?", command="echo hi", description="",
        smart_denied=False, request_id="h1", actions=[("Allow once", "once", "primary"), ("Deny", "deny", "danger")]))
    sent = a._client.named("send_message")[before:]
    ok(r.success and sent[0]["chat_id"] == GROUP and [b["label"] for b in sent[0]["buttons"]] == ["Allow once", "Deny"],
       "Hermes's own prompt is posted in the group with its own choices")
    ok(len(sent) == 2 and sent[1]["chat_id"] == MAIN and "Bob" in sent[1]["content"] and "buttons" not in sent[1],
       "the owner gets a private notice, with no buttons (notification only)")
    ok(not resolved and not taps, "nothing is answered by the plugin")
    mid = r.message_id
    refusals[GUEST] = "Bob"
    a.events.clear()
    await a._on_group_message(msg("Allow once", sender=GUEST, answered_button=mid, button_index=0), GROUP, "t1", GUEST,
                              {"user_id": GUEST, "name": "Bob"})
    ok(not taps and not a.events, "a guest's tap is refused by Hermes's check and never reaches the agent")
    again = a._client.named("send_message")[-1]
    ok(a._client.named("delete_message")[-1]["message_id"] == mid, "the used card is taken down (it would show the guest's choice)")
    ok(again["chat_id"] == GROUP and again.get("buttons") and mid not in a._cards and len(a._cards) == 1,
       "after a refused tap the same card is posted again (a card takes one answer)")
    mid = next(iter(a._cards))
    await a._on_group_message(msg("Allow once", sender=OWNER, name="Ann", answered_button=mid, button_index=0), GROUP, "t2", OWNER,
                              {"user_id": OWNER, "name": "Ann"})
    ok(taps == [("sk-1", "once", "h1", OWNER)] and not a.events, "the owner's tap goes to Hermes (resolve_gateway_approval_card, with who tapped)")
    deleted = len(a._client.named("delete_message"))
    await a._retire_card("h1", "resolved")
    ok(len(a._client.named("delete_message")) == deleted + 1 and not a._cards, "once Hermes settles it, the card is taken down")
    ok(a._client.named("send_message")[-1]["content"] == "✅ Ann allowed it once: echo hi", "and one line says who answered and how")
    await a._send_exec_approval_prompt(ExecApprovalPrompt(
        chat_id=GROUP, session_key="sk-1", text="Approve?", command="rm x", description="",
        smart_denied=False, request_id="h9", actions=[("Allow once", "once", "primary"), ("Deny", "deny", "danger")]))
    await a._retire_card("h9", "timeout")
    ok(not a._cards and a._client.named("send_message")[-1]["content"].startswith("⌛ No answer in time") ,
       "no answer in time: the card is taken down and the group is told it wasn't run")
    r = await a.send_exec_approval(MAIN, "ls", "sk-main", request_id="h7")
    ok(not r.success, "the owner's own chats keep Hermes's usual approval prompt")
    actor.approval_refusal = real_refusal
    auth = {"approvers": ["*"], "chat_type": "group", "requester_id": GUEST}
    ok(actor.may_answer(auth, OWNER, extra=a.config.extra, commands=("approve",)) and
       not actor.may_answer(auth, GUEST, extra=a.config.extra, commands=("approve",)),
       "Hermes's own rule: the owner may approve in the group, the guest who asked may not")
    a.events.clear()

    # --- scheduled jobs ------------------------------------------------------------------------------
    jobs = [
        {"id": "j1", "name": "Daily stretch", "schedule_display": "every day at 9:07am", "enabled": True, "state": "scheduled",
         "next_run_at": "2026-12-18T09:07:00-08:00", "deliver": "origin", "origin": {"platform": "bluechatbox", "chat_id": MAIN}},
        {"id": "j2", "name": "Gift reminder", "schedule_display": "once", "enabled": False, "state": "paused",
         "next_run_at": None, "deliver": "origin", "origin": {"platform": "bluechatbox", "chat_id": "side-1"}},
        {"id": "j3", "name": "Done one", "enabled": False, "state": "completed", "deliver": "origin", "origin": {"platform": "bluechatbox", "chat_id": MAIN}},
        {"id": "j4", "name": "Telegram job", "enabled": True, "state": "scheduled", "deliver": "origin", "origin": {"platform": "telegram", "chat_id": "t"}},
        {"id": "j5", "name": "CLI job to BlueChatBox", "schedule_display": "every 1h", "enabled": True, "state": "scheduled", "deliver": "bluechatbox"},
    ]
    calls = []
    cron = types.ModuleType("cron.jobs")
    cron.list_jobs = lambda include_disabled=False: [dict(j) for j in jobs]
    def setj(i, **kw):
        for j in jobs:
            if j["id"] == i: j.update(kw)
    cron.pause_job = lambda i, reason=None: (calls.append(("pause", i)), setj(i, enabled=False, state="paused"))
    cron.resume_job = lambda i: (calls.append(("resume", i)), setj(i, enabled=True, state="scheduled"))
    cron.remove_job = lambda i: (calls.append(("delete", i)), jobs.remove(next(j for j in jobs if j["id"] == i)))
    cron.update_job = lambda i, u: (calls.append(("update", i, u)), setj(i, **u))
    sys.modules["cron.jobs"] = cron; sys.modules["cron"] = types.ModuleType("cron"); sys.modules["cron"].jobs = cron
    a._chats = {"side-1": {"chat_id": "side-1", "title": "Gifts"}, "side-2": {"chat_id": "side-2", "title": "Trips"}}
    a._side_on = True
    a._home = None
    a._in_cron = lambda fn, *x: fn(*x)
    lst = a._job_list()
    ok([j["job_id"] for j in lst] == ["j1", "j2", "j5"], "the list: jobs made in BlueChatBox or sent there; not finished ones, not other apps'")
    ok(lst[0]["next_run_at"] and not lst[0]["paused"] and "chat_id" not in lst[0], "a main-chat job: next run, no chat")
    ok(lst[1]["paused"] and lst[1]["chat_id"] == "side-1" and "next_run_at" not in lst[1], "a paused side-chat job")
    await a._report_jobs(force=True)
    ok(a._client.named("report_scheduled_jobs")[-1]["jobs"] == lst, "reported with report_scheduled_jobs")
    n0 = len(a._client.named("report_scheduled_jobs"))
    await a._report_jobs()
    ok(len(a._client.named("report_scheduled_jobs")) == n0, "an unchanged list isn't sent again")
    await a._on_chat_event({"type": "job.pause", "job_id": "j1"})
    ok(calls[-1] == ("pause", "j1") and a._client.named("report_scheduled_jobs")[-1]["jobs"][0]["paused"], "Pause from the app pauses it, and the list follows")
    await a._on_chat_event({"type": "job.resume", "job_id": "j2", "move_to_chat_id": "side-2"})
    ok(("update", "j2", {"origin": {"platform": "bluechatbox", "chat_id": "side-2", "chat_name": a._chat_name("side-2")}, "deliver": "origin"}) in calls
       and calls[-1] == ("resume", "j2"), "Resume with a new chat moves the job there first")
    await a._on_chat_event({"type": "job.delete", "job_id": "j4"})
    ok(not [c for c in calls if c[0] == "delete"], "a job the list doesn't show can't be deleted from the app")
    await a._on_chat_event({"type": "job.delete", "job_id": "j5"})
    ok(calls[-1] == ("delete", "j5"), "Delete from the app removes it")

    # --- encryption: a group isn't part of the pair ---------------------------------------------------
    e2e = sys.modules["bcbplug.e2e"]
    E = e2e.E2e.__new__(e2e.E2e)
    E.state = {"owner_chat_id": MAIN}; E.is_pair_chat = lambda c: c in ("side-1",); E._st = {"need": {MAIN: 3}}; E._device = None
    E._held_logged = set()
    s = await E._guard_off(GROUP, {"on": False})
    ok(not s.get("held"), "with the pair encrypted, a group's own (off) state isn't held: replies there go out")
    s = await E._guard_off("side-1", {"on": False})
    ok(s.get("held"), "a side chat of the pair still needs the owner's signed off")

asyncio.run(main())
print(f"\nAll {n} checks passed.")
