"""``hermes bluechatbox`` commands: connect, status, disconnect, encryption accept-off."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import sys
import time

from .client import (
    DEFAULT_BASE,
    BcbClient,
    BcbError,
    clear_state,
    account_removed,
    confirm_removed,
    forget_agent,
    greeting,
    is_connected_state,
    load_state,
    refused_sign_in,
    save_state,
    sign_up,
    state_dir,
    state_path,
)
from .e2e import guard

WAIT_MINUTES = 15
HELLO_WAIT = 90  # seconds a gateway gets to come up and say hello


def register_cli(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="bluechatbox_cmd")
    c = sub.add_parser("connect", help="Give this agent a BlueChatBox account and link it to you")
    c.add_argument("--name", default=None, help="The agent's name in BlueChatBox (default: Hermes)")
    c.add_argument("--owner", default=None, help="Your BlueChatBox username or account email")
    c.add_argument("--base-url", default=None, help=argparse.SUPPRESS)
    c.add_argument("--force", action="store_true", help="Replace an existing connection")
    sub.add_parser("status", help="Show the BlueChatBox connection")
    sub.add_parser("disconnect", help="Forget this agent's BlueChatBox sign-in on this computer")
    enc = sub.add_parser("encryption", help="End-to-end encryption with your agent")
    esub = enc.add_subparsers(dest="bluechatbox_enc_cmd")
    esub.add_parser(
        "accept-off",
        help="BlueChatBox shows encryption as off but your app couldn't send its signed confirmation: send unencrypted again",
    )


def dispatch(args: argparse.Namespace) -> int:
    cmd = getattr(args, "bluechatbox_cmd", None) or "status"
    try:
        if cmd == "connect":
            code = asyncio.run(_connect(args))
            state = load_state()
            return _bring_up(state) if code == 0 and state and state.get("hello") else code
        if cmd == "disconnect":
            return _disconnect()
        if cmd == "encryption":
            return _encryption(args)
        return asyncio.run(_status())
    except KeyboardInterrupt:
        print("\nStopped. Run `hermes bluechatbox connect` again to continue.")
        return 130
    except BcbError as e:
        print(f"Error: {e}")
        return 1


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def _yes(prompt: str) -> bool:
    """A question whose usual answer is yes (Enter). Without a terminal nobody can answer, so it's no."""
    return sys.stdin.isatty() and sys.stdout.isatty() and _ask(prompt).lower() in ("", "y", "yes")


def _show_qr(link: str) -> None:
    """The link as a code to scan with a phone, where it can be drawn."""
    if not sys.stdout.isatty():
        return
    try:
        import qrcode  # comes with Hermes

        q = qrcode.QRCode(border=2)
        q.add_data(link)
        q.print_ascii(invert=True)
    except Exception:
        pass


def _hermes_command(*args: str) -> list:
    try:
        from hermes_cli.chat_launch import hermes_command  # Hermes's own way to run itself, offered to plugins

        return hermes_command(args)
    except Exception:  # an older Hermes
        return [shutil.which("hermes") or "hermes", *args]


def _hermes(*args: str) -> int:
    """Run one of Hermes's own commands, in this terminal: it asks its own questions there."""
    try:
        return subprocess.call(_hermes_command(*args))
    except OSError:
        return 1


def _hermes_says(*args: str) -> str:
    """What one of Hermes's own read-only commands prints."""
    try:
        r = subprocess.run(_hermes_command(*args), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60, check=False)
        return r.stdout or ""
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ""


def _gateway() -> tuple:
    """(is the gateway running, is it a background service), from Hermes's own status commands. None: it didn't say."""
    try:
        service = json.loads(_hermes_says("gateway", "service-status", "--json")).get("installed")
    except (ValueError, AttributeError):
        service = None
    status = _hermes_says("gateway", "status")
    if "default-profile multiplexer" in status:  # the default profile's gateway serves this one, and restarts it
        return True, True
    running = None
    if re.search(r"detached (gateway|fallback) process is running", status, re.I):
        pass  # beside its service, or instead of it: not ours to sort out
    elif re.search(r"Gateway is running|supervised by launchd|gateway service is running|Gateway process running", status):
        running = True
    elif re.search(r"Gateway is not running|gateway service is stopped|No gateway process detected|not loaded", status):
        running = False
    return running, service if isinstance(service, bool) else None


def _said_hello(seconds: float) -> bool:
    """The gateway sends the first hello once it's connected, and then takes it out of the saved state."""
    end = time.time() + seconds
    while True:
        s = load_state()
        if is_connected_state(s) and not s.get("hello"):
            return True
        if time.time() >= end:
            return False
        time.sleep(0.5)


def _bring_up(state: dict) -> int:
    """Hermes takes in a new messenger when its gateway starts. Offer that, never do it unasked; before a restart
    Hermes itself lists any running work and asks again."""
    running, service = _gateway()
    if running is None or service is None:  # never guess: a restart could stop a gateway in someone's open window
        print(f"\nOne step left: restart Hermes's gateway. {state['agent_name']} then says hello in BlueChatBox.\n"
              "  hermes gateway restart   (not running yet? hermes gateway)")
        return 0
    left = "restart Hermes's gateway" if running else "start Hermes's gateway"
    command = "hermes gateway restart" if running else "hermes gateway start" if service else "hermes gateway"
    if running and not service:
        command = "hermes gateway   (after stopping it where it runs now, with Ctrl+C)"
    elif service:
        q = ("Hermes needs a restart before your agent can answer. Restart its gateway now? [Y/n] " if running
             else "Hermes's gateway isn't running. Start it now, so your agent can answer? [Y/n] ")
        if _yes(q) and _hermes("gateway", "restart" if running else "start") == 0:
            print("Waiting for your agent to come online...")
            if _said_hello(HELLO_WAIT):
                print(f"\nDone. {state['agent_name']} just said hello in BlueChatBox and is ready to answer.")
                return 0
    elif _yes("Hermes's gateway isn't running. Start it now? It runs in this window until you close it. [Y/n] "):
        print(f"{state['agent_name']} says hello in BlueChatBox in a moment. To start it again later: hermes gateway")
        return _hermes("gateway")
    print(f"\nOne step left: {left}. {state['agent_name']} then says hello in BlueChatBox.\n  {command}")
    return 0


def _configure_hermes(state: dict) -> None:
    """Let the owner (and only the owner) talk to the agent, and make the owner chat the home channel."""
    try:
        from hermes_cli.config import save_env_value

        save_env_value("BLUECHATBOX_ALLOWED_USERS", state["owner_user_id"])
        save_env_value("BLUECHATBOX_HOME_CHANNEL", state["owner_chat_id"])
    except Exception as e:  # managed installs can't write .env
        print(f"Note: couldn't update ~/.hermes/.env ({e}). Set BLUECHATBOX_ALLOWED_USERS={state['owner_user_id']} yourself.")


async def _connect(args: argparse.Namespace) -> int:
    state = load_state()
    if state and not args.force and await account_removed(state):
        print(f"{state.get('agent_name')} was removed in BlueChatBox. Connecting a new agent.")
        forget_agent(state)
        state = None
    if is_connected_state(state) and state.get("hello") and not args.force:
        return 0  # approved earlier, but the gateway hasn't started since: only that is left
    if is_connected_state(state) and not args.force:
        print(f"Already connected as {state.get('agent_name')} (owner: {state.get('owner_name') or state.get('owner_user_id')}).")
        print("To start over with a new agent account: hermes bluechatbox connect --force")
        return 0

    resuming = bool(state and state.get("refresh_token") and not state.get("owner_chat_id") and not args.force)
    if not resuming:
        base = (args.base_url or DEFAULT_BASE).rstrip("/")
        name = args.name or _ask("Name for your agent in BlueChatBox [Hermes]: ") or "Hermes"
        owner = args.owner
        if owner is None:
            print("To approve your agent from a notification on your phone, enter your BlueChatBox username or email.")
            owner = _ask("Your BlueChatBox username or email (Enter to use a link instead): ")
        r = await sign_up(base, name, owner or None)
        creds = r.get("credentials") or {}
        claim = r.get("claim") or {}
        state = {
            "base_url": base,
            "agent_id": r.get("agent_id"),
            "agent_name": r.get("name") or name,
            "access_token": creds.get("access_token"),
            "refresh_token": creds.get("refresh_token"),
            "access_expires_at": time.time() + int(creds.get("expires_in") or 3600),
            "claim_code": claim.get("code"),
            "claim_uri": claim.get("claim_uri"),
            "owner_requested": bool(owner),
        }
        save_state(state)
        print()
        print(f"Created {state['agent_name']} (AI) on BlueChatBox.")
    else:
        print(f"Continuing to connect {state.get('agent_name')}.")

    if state.get("owner_requested"):
        print("Open BlueChatBox on your phone and tap Approve on the request.")
        print(f"Or enter link code {state.get('claim_code')} in BlueChatBox Settings > AI agents.")
    else:
        print(f"Open this link, sign in to BlueChatBox and approve your agent:\n  {state.get('claim_uri')}")
        _show_qr(str(state.get("claim_uri") or ""))
        print(f"Or enter link code {state.get('claim_code')} in BlueChatBox Settings > AI agents.")
    print("Waiting for your approval... (Ctrl+C to stop; run this command again to continue)")

    client = BcbClient(state)
    guard(client, state, state_dir() / "e2e")
    try:
        deadline = time.time() + WAIT_MINUTES * 60
        who = {}
        while time.time() < deadline:
            who = await client.call("whoami") or {}
            if who.get("claimed") and (who.get("owner") or {}).get("user_id"):
                break
            await asyncio.sleep(3)
        else:
            print(f"No approval after {WAIT_MINUTES} minutes. Run `hermes bluechatbox connect` again to keep waiting.")
            return 1
        owner = who.get("owner") or {}
        owner_name = owner.get("name") or owner.get("display_name") or owner.get("username") or "someone"
        if _ask(f"\nApproved by {owner_name}. Is this you? [y/N] ").lower() not in ("y", "yes"):
            print("Not connected. Remove the agent in BlueChatBox Settings > AI agents, then run "
                  "`hermes bluechatbox connect --force`.")
            return 1
        dm = await client.call("open_owner_dm") or {}
        state["owner_user_id"] = owner.get("user_id")
        state["owner_name"] = owner_name
        state["owner_chat_id"] = dm.get("chat_id")
        # A new chat, read from its beginning: what the owner writes before the first start is answered, not skipped.
        state["cursor"] = {state["owner_chat_id"]: 0}
        # Said by the gateway once it's connected, so nobody answers a hello before the agent can.
        state["hello"] = greeting(dm, "plain", "Hi! I'm your Hermes agent, now connected to BlueChatBox. What can I help you with?")
        for k in ("claim_code", "claim_uri", "owner_requested"):
            state.pop(k, None)
        save_state(state)
    finally:
        await client.aclose()

    _configure_hermes(state)
    print()
    print(f"Connected. {state['agent_name']} is now your contact in BlueChatBox.")
    return 0


async def _status() -> int:
    s = load_state()
    if not s:
        print("Not connected. Run: hermes bluechatbox connect")
        return 1
    if not is_connected_state(s):
        print(f"Waiting for approval of {s.get('agent_name')}. Run `hermes bluechatbox connect` to continue.")
        return 1
    client = BcbClient(s)
    try:
        who = await client.call("whoami") or {}
        ok = bool(who.get("claimed"))
    except BcbError as e:
        if await confirm_removed(s, e):
            print(f"{s.get('agent_name')} was removed in BlueChatBox. To connect again, run: hermes bluechatbox connect")
            return 1
        print(f"Connected as {s.get('agent_name')}, but BlueChatBox didn't answer: {e}")
        if refused_sign_in(e):
            print("If you removed this agent in BlueChatBox, run: hermes bluechatbox connect --force")
        return 1
    finally:
        await client.aclose()
    print(f"Connected as {s.get('agent_name')} (AI). Owner: {s.get('owner_name') or s.get('owner_user_id')}.")
    print(f"Account active: {'yes' if ok else 'no'}. State: {state_path()}")
    return 0 if ok else 1


def _encryption(args: argparse.Namespace) -> int:
    if getattr(args, "bluechatbox_enc_cmd", None) != "accept-off":
        print("Usage: hermes bluechatbox encryption accept-off")
        return 2
    from .client import state_dir
    from .e2e import accept_off_locally

    accept_off_locally(state_dir() / "e2e")
    print("Done. If BlueChatBox shows encryption as off for this agent, Hermes sends unencrypted again from its next check.")
    return 0


def _disconnect() -> int:
    s = load_state()
    if not s:
        print("Not connected.")
        return 0
    clear_state()
    print(f"Forgot {s.get('agent_name')}'s BlueChatBox sign-in on this computer.")
    print("To remove the agent from your account too, open BlueChatBox Settings > AI agents.")
    return 0
