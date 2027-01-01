"""BlueChatBox client: agent sign-up, tokens and MCP tool calls.

Talks only to the BlueChatBox server the agent signed up with (https://bluechatbox.com by
default). The agent's tokens are kept in this plugin's own data folder in the active Hermes profile
(<hermes home>/plugin-data/bluechatbox/state.json), readable only by you.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

DEFAULT_BASE = "https://bluechatbox.com"
VERSION = "0.9.12"
# Send our own User-Agent: some default client signatures are refused by the BlueChatBox firewall.
USER_AGENT = f"hermes-bluechatbox/{VERSION}"


class BcbError(Exception):
    """A BlueChatBox call failed."""


class BcbAuthError(BcbError):
    """The agent's sign-in is no longer valid; connect again."""


class BcbRemovedError(BcbAuthError):
    """BlueChatBox says the agent's account is gone: its owner removed it."""


# ---------------------------------------------------------------------------
# State file (tokens, owner chat, read position)
# ---------------------------------------------------------------------------


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def state_dir() -> Path:
    """This plugin's data folder in the active Hermes profile: <hermes home>/plugin-data/bluechatbox."""
    try:
        from plugins.plugin_storage import plugin_data_dir

        return Path(plugin_data_dir("bluechatbox"))
    except ImportError:  # Hermes releases before plugin_storage: same folder
        return _hermes_home() / "plugin-data" / "bluechatbox"


def state_path() -> Path:
    return state_dir() / "state.json"


def load_state() -> Optional[Dict[str, Any]]:
    try:
        return json.loads(state_path().read_text())
    except (OSError, ValueError):
        return None


_TOKEN_KEYS = ("access_token", "refresh_token", "access_expires_at")


class _FileLock:
    """Cross-process lock, so the gateway, cron and CLI never renew the agent's sign-in at the same time."""

    def __init__(self) -> None:
        self._fd: Optional[int] = None

    def __enter__(self):
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(d / "state.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            import fcntl

            fcntl.flock(self._fd, fcntl.LOCK_EX)
        except ImportError:  # Windows: in-process safety only
            pass
        return self

    def __exit__(self, *exc):
        try:
            import fcntl

            fcntl.flock(self._fd, fcntl.LOCK_UN)
        except ImportError:
            pass
        os.close(self._fd)


def _write_state(state: Dict[str, Any]) -> None:
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    tmp = d / f"state.json.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, state_path())


def _adopt_newer_tokens(state: Dict[str, Any], disk: Optional[Dict[str, Any]]) -> None:
    """If another process renewed the sign-in since we read it, take its newer tokens."""
    if disk and disk.get("agent_id") == state.get("agent_id") and float(disk.get("access_expires_at") or 0) > float(
        state.get("access_expires_at") or 0
    ):
        for k in _TOKEN_KEYS:
            if k in disk:
                state[k] = disk[k]


def save_state(state: Dict[str, Any]) -> None:
    if state.get("agent_id") in _removed:
        return
    with _FileLock():
        _adopt_newer_tokens(state, load_state())
        _write_state(state)


# ---------------------------------------------------------------------------
# An agent its owner removed
#
# The owner can remove the agent in BlueChatBox, which deletes its account. The saved sign-in is given up only
# when BlueChatBox says so in plain words ("agent_removed"), twice in a row: a short outage or a refused sign-in
# is not enough.
# ---------------------------------------------------------------------------

_REFUSED = re.compile(r"Connect through OAuth|No profile|\((?:400|401|403)\)|invalid_grant|invalid_token")
_removed: set = set()  # agents given up here: nothing saves their sign-in again


def refused_sign_in(e: BaseException) -> bool:
    """BlueChatBox refused the sign-in (it wasn't merely out of reach)."""
    return isinstance(e, BcbAuthError) or bool(_REFUSED.search(str(e)))


async def _ask_removed(state: Dict[str, Any]) -> bool:
    c = BcbClient(state)
    try:
        await c.call_raw("whoami")
        return False
    except BcbRemovedError:
        return True
    except Exception:
        return False
    finally:
        await c.aclose()


REMOVED_GAP = 2.0


async def confirm_removed(state: Dict[str, Any], e: BaseException) -> bool:
    """Whether this failure means the account is gone; asks BlueChatBox a second time before saying yes."""
    if state.get("agent_id") and state.get("agent_id") in _removed:
        return True
    if not isinstance(e, BcbRemovedError):
        return False
    await asyncio.sleep(REMOVED_GAP)
    return await _ask_removed(state)


async def account_removed(state: Dict[str, Any]) -> bool:
    """Is a saved agent's account gone?"""
    return await _ask_removed(state) and await confirm_removed(state, BcbRemovedError("agent_removed"))


def forget_agent(state: Dict[str, Any]) -> None:
    """Forget a removed agent's sign-in, unless another agent has been connected here meanwhile."""
    with _FileLock():
        if state.get("agent_id"):
            _removed.add(state["agent_id"])
        disk = load_state()
        if disk and disk.get("agent_id") == state.get("agent_id"):
            clear_state()


def greeting(dm: Any, kind: str, english: str) -> str:
    """The first hello, in the owner's language when BlueChatBox gives it."""
    g = dm.get("greetings") if isinstance(dm, dict) else None
    t = g.get(kind) if isinstance(g, dict) else None
    return t.strip() if isinstance(t, str) and t.strip() and len(t) <= 1000 else english


def clear_state() -> bool:
    try:
        state_path().unlink()
        return True
    except FileNotFoundError:
        return False


def is_connected_state(state: Optional[Dict[str, Any]]) -> bool:
    return bool(state and state.get("refresh_token") and state.get("owner_chat_id"))


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _headers(token: Optional[str] = None) -> Dict[str, str]:
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": USER_AGENT,
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _parse_rpc(text: str) -> Dict[str, Any]:
    """MCP answers either as JSON or as a one-event stream (``data: {...}``)."""
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(text)


async def sign_up(base: str, name: str, owner: Optional[str] = None) -> Dict[str, Any]:
    """Create an Assistant agent account. With ``owner`` that person gets a request to approve it."""
    body: Dict[str, Any] = {"type": "anonymous", "kind": "assistant", "name": name}
    if owner:
        body["owner"] = owner
    async with httpx.AsyncClient(timeout=30.0) as http:
        r = await http.post(f"{base}/agent/identity", json=body, headers=_headers())
    if r.status_code == 429:
        raise BcbError("Too many sign-ups from this network right now. Try again in an hour.")
    if r.status_code >= 400:
        raise BcbError(f"BlueChatBox sign-up failed ({r.status_code}): {r.text[:200]}")
    return r.json()


class BcbClient:
    """Calls BlueChatBox MCP tools as the agent, refreshing its token when needed."""

    def __init__(self, state: Dict[str, Any], persist=save_state):
        self.state = state
        self._persist = persist
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=False)
        self._refresh_lock = asyncio.Lock()
        self._rpc_id = 0
        self.e2e = None  # e2e.E2e, set by the gateway adapter

    @property
    def base(self) -> str:
        return (self.state.get("base_url") or DEFAULT_BASE).rstrip("/")

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _access_token(self, force: bool = False) -> str:
        s = self.state
        if not force and s.get("access_token") and float(s.get("access_expires_at") or 0) > time.time() + 60:
            return s["access_token"]
        async with self._refresh_lock:
            # Another call may have renewed while we waited.
            if not force and s.get("access_token") and float(s.get("access_expires_at") or 0) > time.time() + 60:
                return s["access_token"]
            return await asyncio.get_running_loop().run_in_executor(None, self._renew_blocking, force)

    def _renew_blocking(self, force: bool) -> str:
        """Renew under the cross-process lock. Each renewal key works once, so a second process
        renewing with the same key would sign the agent out: always start from the newest saved keys."""
        s = self.state
        with _FileLock():
            stale_token = s.get("access_token")
            _adopt_newer_tokens(s, load_state())
            fresh = float(s.get("access_expires_at") or 0) > time.time() + 60
            if fresh and (not force or s.get("access_token") != stale_token):
                return s["access_token"]
            if not s.get("refresh_token"):
                raise BcbAuthError("Not connected to BlueChatBox. Run: hermes bluechatbox connect")
            r = httpx.post(
                f"{self.base}/agent/token",
                # with its id, a removed agent is told so
                json={"refresh_token": s["refresh_token"], **({"user_id": s["agent_id"]} if s.get("agent_id") else {})},
                headers=_headers(),
                timeout=30.0,
            )
            if r.status_code in (400, 401):
                if '"agent_removed"' in r.text:
                    raise BcbRemovedError("agent_removed: this agent was removed in BlueChatBox")
                raise BcbAuthError("The BlueChatBox sign-in has expired. Run: hermes bluechatbox connect")
            if r.status_code >= 400:
                raise BcbError(f"BlueChatBox token refresh failed ({r.status_code})")
            t = r.json()
            # Each renewal also gives a new renewal key: save both at once.
            s["access_token"] = t["access_token"]
            s["refresh_token"] = t.get("refresh_token") or s["refresh_token"]
            s["access_expires_at"] = time.time() + int(t.get("expires_in") or 3600)
            _write_state(s)
            return s["access_token"]

    async def call(self, name: str, args: Optional[Dict[str, Any]] = None, timeout: float = 60.0) -> Any:
        """Call one MCP tool and return its structured result. While end-to-end encryption is on for
        the owner's chats, e2e.E2e encrypts and decrypts here (see e2e.py)."""
        e = self.e2e
        if e is not None:  # also before encryption is ready: E2e.call then guards sends (see E2e._not_ready)
            return await e.call(name, args or {}, timeout)
        return await self.call_raw(name, args, timeout)

    async def call_raw(self, name: str, args: Optional[Dict[str, Any]] = None, timeout: float = 60.0) -> Any:
        """Call one MCP tool as is."""
        for attempt in (0, 1):
            token = await self._access_token(force=attempt == 1)
            self._rpc_id += 1
            body = {
                "jsonrpc": "2.0",
                "id": self._rpc_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": args or {}},
            }
            r = await self._http.post(f"{self.base}/mcp", json=body, headers=_headers(token), timeout=timeout)
            if r.status_code == 401 and attempt == 0:
                continue
            if r.status_code >= 400:
                raise BcbError(f"BlueChatBox {name} failed ({r.status_code}): {r.text[:200]}")
            msg = _parse_rpc(r.text)
            if msg.get("error"):
                raise BcbError(f"BlueChatBox {name}: {msg['error'].get('message', 'error')}")
            result = msg.get("result") or {}
            if result.get("isError"):
                texts = [c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text"]
                if texts and texts[0].startswith("agent_removed:"):
                    raise BcbRemovedError(texts[0])
                raise BcbError(" ".join(texts) or f"BlueChatBox {name} failed")
            if "structuredContent" in result:
                return result["structuredContent"]
            texts = [c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text"]
            joined = "\n".join(texts)
            try:
                return json.loads(joined)
            except ValueError:
                return {"text": joined}
        raise BcbAuthError("BlueChatBox refused the agent's sign-in. Run: hermes bluechatbox connect")
