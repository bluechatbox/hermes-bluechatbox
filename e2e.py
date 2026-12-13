"""End-to-end encryption (MLS, RFC 9420) for the chats between the agent and its owner.

The same protocol as BlueChatBox's apps and its OpenClaw and Pi plugins: one MLS group per
owner<->agent pair, named by their main chat (side chats share it); members are every e2e device of
the owner and this plugin install. The server never sees a key or a message: it hands out key
packages, keeps commits in one order and passes welcomes.

This sits under BcbClient.call: once the owner's account has the feature, send_message and
edit_message to an encrypted chat are encrypted here, and read_messages / wait_for_messages /
list_owner_chats come back with text and titles decrypted, so the rest of the plugin works as before.

The MLS core is the ``bluechatbox-mls`` package from PyPI (mls-rs, built and published by
https://github.com/bluechatbox/bluechatbox-mls). Without it this module stays off and the plugin
works as before: it registers no encryption device, so the owner can't turn encryption on.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import platform
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

try:  # the optional MLS core
    import bcb_mls as _mls  # type: ignore
except Exception:  # not installed, or no wheel for this computer
    _mls = None

PLACEHOLDER = "🔒 Encrypted message"
BEFORE_DEVICE = "🔒 Sent before this agent was added to the encrypted chat"
MAX_PLAIN = 5000
MAX_FILE = 20 * 1024 * 1024  # the MCP upload_file limit
FILE_LINK = "https://bluechatbox.com/e2e-file/"


# Tools that send something to a chat: refused before encryption is ready if the chat is encrypted.
_SENDS = {"send_message", "send_file", "edit_message", "new_chat", "set_chat_title", "create_poll", "report_scheduled_jobs"}

# Test stand-in for the SSRF-safe HTTP client (production uses Hermes's utils.url_safety).
_NET: Dict[str, Any] = {}


def _check_link(url: str) -> None:
    u = urlparse(url)
    if u.scheme != "https":
        raise ValueError("Only https links can be fetched")
    if u.username or u.password:
        raise ValueError("Links with a user name or password can't be fetched")
    if u.port not in (None, 443):
        raise ValueError("Only links on the standard https port can be fetched")


async def _safe_client(url: str, **kw: Any) -> Any:
    """An httpx client that checks every connection and redirect against private, loopback, link-local
    and other internal addresses (Hermes's own SSRF guard), after checking the link itself."""
    _check_link(url)
    if _NET.get("client"):
        return _NET["client"](**kw)
    try:
        from utils.url_safety import async_is_safe_url, create_ssrf_safe_async_client, redirect_target_from_response
    except ImportError:
        raise ValueError("This Hermes version can't fetch links safely; update Hermes, or send the file's data instead of a link")
    if not await async_is_safe_url(url):
        raise ValueError("Blocked link to a private or internal address")

    async def recheck(response: Any) -> None:
        target = redirect_target_from_response(response)
        if target:
            _check_link(target)
            if not await async_is_safe_url(target):
                raise ValueError("Blocked redirect to a private or internal address")

    return create_ssrf_safe_async_client(event_hooks={"response": [recheck]}, **kw)


def _saved_on(folder: Path, chat: str) -> Optional[bool]:
    """The last on/off this install confirmed for a chat, from its saved state (no lock needed to read)."""
    try:
        v = (json.loads((folder / "state.json").read_text()).get("on") or {}).get(chat)
        return v if isinstance(v, bool) else None
    except (OSError, ValueError, AttributeError):
        return None


def available() -> bool:
    """True when the MLS core can be loaded on this computer."""
    return _mls is not None


def _b64(b: bytes) -> str:
    return base64.b64encode(bytes(b)).decode()


def _unb64(s: str) -> bytes:
    # The server wraps base64 every 76 characters: ignore whitespace.
    return base64.b64decode(re.sub(r"\s+", "", str(s)))


def _gid(main: str) -> bytes:
    return main.encode()


def _key_of(mid: str, msg: str) -> str:
    """A message can be edited, so a decrypted copy is kept per message id *and* ciphertext."""
    h = base64.urlsafe_b64encode(hashlib.sha256(msg.encode()).digest()).decode().rstrip("=")
    return f"{mid}:{h[:16]}"


def _title_key(msg: str) -> str:
    return "t:" + base64.urlsafe_b64encode(hashlib.sha256(msg.encode()).digest()).decode().rstrip("=")


def _user_id_from_token(token: str) -> str:
    part = token.split(".")[1]
    part += "=" * (-len(part) % 4)
    sub = json.loads(base64.urlsafe_b64decode(part)).get("sub")
    if not sub:
        raise ValueError("no user id in the access token")
    return str(sub)


def _sniff(b: bytes) -> Optional[str]:
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:2] == b"\xff\xd8":
        return "image/jpeg"
    if b[:3] == b"GIF":
        return "image/gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[:5] == b"%PDF-":
        return "application/pdf"
    return None


def _image_size(b: bytes) -> Dict[str, int]:
    try:
        if b[:8] == b"\x89PNG\r\n\x1a\n" and len(b) > 24:
            return {"width": int.from_bytes(b[16:20], "big"), "height": int.from_bytes(b[20:24], "big")}
        if b[:3] == b"GIF" and len(b) > 10:
            return {"width": int.from_bytes(b[6:8], "little"), "height": int.from_bytes(b[8:10], "little")}
        if b[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(b):
                if b[i] != 0xFF:
                    i += 1
                    continue
                m = b[i + 1]
                ln = int.from_bytes(b[i + 2 : i + 4], "big")
                if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
                    return {"height": int.from_bytes(b[i + 5 : i + 7], "big"), "width": int.from_bytes(b[i + 7 : i + 9], "big")}
                i += 2 + ln
    except Exception:
        pass
    return {}


def _kind_of(mime: str) -> str:
    if mime.startswith("image/") and mime != "image/svg+xml":
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "voice"
    return "file"


def _write_secret(p: Path, data: bytes) -> None:
    """Written like the agent's tokens: owner-only file, replaced in one step."""
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, p)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class E2e:
    """Encryption for one agent install. One process at a time owns the MLS state (the gateway)."""

    def __init__(self, client: Any, state: Dict[str, Any], folder: Path, persist: Callable[[Dict[str, Any]], None]):
        self.c = client
        self.state = state  # the plugin's state.json (tokens, owner chat, ...)
        self.dir = folder
        self._persist = persist
        self.active = False
        self._device: Any = None
        self._st: Dict[str, Any] = {}
        self._plain: Dict[str, Dict[str, Any]] = {}
        self._plain_dirty = False
        self._lost_device: Optional[str] = None
        self._lock = asyncio.Lock()
        self._states: Dict[str, Any] = {}
        self._sent_chat: Dict[str, str] = {}
        self._synced: Dict[str, Dict[str, float]] = {}
        self._files: Dict[str, Dict[str, Any]] = {}
        self._last_on: Optional[bool] = None
        self._known_on: Dict[str, bool] = {}  # last confirmed on/off per chat (also saved in state.json)
        self.on_change: Optional[Callable[[bool], Any]] = None
        self.on_devices_added: Optional[Callable[[], Any]] = None
        self._ticker: Optional[asyncio.Task] = None
        self._retry: Optional[asyncio.Task] = None
        self.retry_s = 60.0
        self.on_ready: Optional[Callable[[], Any]] = None

    # -- lifecycle ------------------------------------------------------------

    @property
    def owner_chat(self) -> Optional[str]:
        return self.state.get("owner_chat_id")

    def _take_lock(self) -> bool:
        p = self.dir / "lock"
        self.dir.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(str(os.getpid()))
                return True
            except FileExistsError:
                try:
                    pid = int(p.read_text().strip() or 0)
                except (OSError, ValueError):
                    pid = 0
                if pid == os.getpid():
                    return True
                if pid and _pid_alive(pid):
                    return False
                try:
                    p.unlink()
                except OSError:
                    pass
        return False

    def release(self) -> None:
        for t in (self._ticker, self._retry):
            if t:
                t.cancel()
        p = self.dir / "lock"
        try:
            if p.read_text().strip() == str(os.getpid()):
                p.unlink()
        except OSError:
            pass

    async def start(self) -> bool:
        """Call once when the gateway starts. Turns encryption handling on if the owner's account has
        the feature and registers this install as a device, so the owner can switch encryption on."""
        # Until this returns True, sends to an encrypted chat are refused (E2e.call → _not_ready).
        if _mls is None or not self.owner_chat:
            return False
        if await self._try_start():
            return True
        # Not ready (server not answering, not offered to this account yet, another process holding the
        # state, a failed setup step): keep trying in the background.
        self._retry = asyncio.get_running_loop().create_task(self._retry_start())
        return False

    async def _retry_start(self) -> None:
        while not self.active:
            await asyncio.sleep(self.retry_s)
            try:
                if await self._try_start() and self.on_ready:
                    self.on_ready()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("bluechatbox e2e: %s", e)

    async def _try_start(self) -> bool:
        try:
            s = await self.chat_state(self.owner_chat, fresh=True)
        except Exception as e:
            logger.warning("bluechatbox e2e: %s", e)
            return False
        if not s.get("available"):
            return False
        if not self._take_lock():
            logger.warning("bluechatbox e2e: another Hermes process holds the encryption state; encrypted chats can't be sent to from this one")
            return False
        try:
            async with self._lock:
                try:
                    await self._load()
                    await self._register()
                    if s.get("on") and s.get("group_chat_id"):
                        await self._sync(s["group_chat_id"], True, True)
                finally:
                    self._save()
        except Exception as e:
            logger.warning("bluechatbox e2e: setup failed, trying again soon: %s", e)
            return False
        self.active = True
        logger.info("bluechatbox: end-to-end encryption ready (%s for your chat)", "on" if s.get("on") else "off")
        self._ticker = asyncio.get_running_loop().create_task(self._tick())
        return True

    async def _tick(self) -> None:
        """Keep the member list current while the gateway runs (a new owner device gets in within a
        minute); top up key packages every 10 minutes."""
        ticks = 0
        while True:
            await asyncio.sleep(60)
            ticks += 1
            try:
                now = await self.chat_state(self.owner_chat, fresh=True)
                async with self._lock:
                    try:
                        if ticks % 10 == 0:
                            await self._register()
                        if now.get("on") and now.get("group_chat_id"):
                            await self._sync(now["group_chat_id"], True, True)
                    finally:
                        self._save()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("bluechatbox e2e: %s", e)

    # -- re-sending after the owner switches encryption -----------------------

    async def resync_pending(self) -> List[Dict[str, Any]]:
        r = await self._e2e("resync_pending")
        if isinstance(r, dict) and isinstance(r.get("chats"), list):
            return r["chats"]
        return r if isinstance(r, list) else []

    async def prepare_resync(self) -> bool:
        """Fresh state and, when on, the new group joined. False while we aren't in it yet."""
        self._states.clear()
        s = await self.chat_state(self.owner_chat, fresh=True)
        if not s.get("on"):
            return True
        if not s.get("group_chat_id"):
            return False
        async with self._lock:
            try:
                await self._load()
                return await self._sync(s["group_chat_id"], True, True)
            finally:
                self._save()

    async def resync_done(self, chat_id: str, since: Optional[str] = None) -> bool:
        args: Dict[str, Any] = {"chat_id": chat_id}
        if since:
            args["since"] = since
        r = await self._e2e("resync_done", args)
        return bool((r or {}).get("cleared"))

    def note_chat(self, message_id: str, chat_id: str) -> None:
        """The chat of a message we sent, so a later edit can be encrypted even if the post went out plain."""
        if message_id and chat_id:
            self._sent_chat[str(message_id)] = chat_id

    # -- state ----------------------------------------------------------------

    async def _e2e(self, action: str, args: Optional[Dict[str, Any]] = None) -> Any:
        return await self.c.call_raw("e2e", {"action": action, **(args or {})})

    async def chat_state(self, chat_id: str, fresh: bool = False) -> Dict[str, Any]:
        hit = self._states.get(chat_id)
        if hit and not fresh and time.time() - hit[0] < 30:
            return hit[1]
        s = await self._e2e("state", {"chat_id": chat_id}) or {}
        self._states[chat_id] = (time.time(), s)
        on = bool(s.get("on"))
        self._known_on[chat_id] = on
        if self._st and self._st.setdefault("on", {}).get(chat_id) is not on:
            self._st["on"][chat_id] = on
            self._save_soon()
        if chat_id == self.owner_chat:
            if self._last_on is not None and self._last_on != bool(s.get("on")) and self.on_change:
                try:
                    self.on_change(bool(s.get("on")))
                except Exception:
                    pass
            self._last_on = bool(s.get("on"))
        return s

    async def _load(self) -> None:
        if self._device is not None:
            return
        user_id = _user_id_from_token(await self.c._access_token())
        st: Optional[Dict[str, Any]] = None
        snap: Optional[bytes] = None
        try:
            st = json.loads((self.dir / "state.json").read_text())
        except (OSError, ValueError):
            pass
        try:
            snap = (self.dir / "mls.bin").read_bytes()
        except OSError:
            pass
        if st and st.get("user_id") == user_id and snap:
            self._st = st
            self._device = _mls.Device.restore(snap)
        else:
            # First start, or the state was lost: a new device. The old one (if we know it) is forgotten
            # on the server, and the owner's next online device adds this one in its place.
            old = self.state.get("e2e_device")
            self._lost_device = old if old and old != (st or {}).get("device_id") else (st or {}).get("device_id")
            self._st = {"user_id": user_id, "device_id": str(uuid.uuid4()), "joined": {}, "gen": {}}
            self._device = _mls.Device(f"{user_id}/{self._st['device_id']}".encode())
            self.state["e2e_device"] = self._st["device_id"]
            self._persist(self.state)
            try:
                (self.dir / "plain.json").unlink()
            except OSError:
                pass
        try:
            self._plain.update(json.loads((self.dir / "plain.json").read_text()))
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        if self._device is None:
            return
        _write_secret(self.dir / "mls.bin", bytes(self._device.export()))
        _write_secret(self.dir / "state.json", json.dumps(self._st).encode())
        if self._plain_dirty:
            rows = sorted(self._plain.items(), key=lambda kv: kv[1].get("at", 0), reverse=True)[:MAX_PLAIN]
            self._plain = dict(rows)
            _write_secret(self.dir / "plain.json", json.dumps(self._plain).encode())
            self._plain_dirty = False

    def _keep(self, key: str, p: Dict[str, Any]) -> None:
        self._plain[key] = p
        self._plain_dirty = True

    async def _register(self) -> None:
        """This install keeps at least 5 unused key packages on the server (tops up to 20)."""
        if self._lost_device:
            try:
                await self._e2e("forget_device", {"device_id": self._lost_device})
            except Exception:
                pass
            self._lost_device = None
        r = await self._e2e("devices", {"user_id": self._st["user_id"]}) or {}
        unused = next((int(x.get("unused") or 0) for x in r.get("devices") or [] if x.get("device_id") == self._st["device_id"]), 0)
        if unused >= 5:
            return
        d = self._device
        system = {"Darwin": "Mac", "Windows": "Windows", "Linux": "Linux"}.get(platform.system(), "a computer")
        args: Dict[str, Any] = {
            "device_id": self._st["device_id"], "platform": "hermes", "label": f"Hermes on {system}",
            "packages": [_b64(d.key_package()) for _ in range(20 - unused)],
        }
        if unused == 0:
            args["last_resort"] = _b64(d.key_package())
        await self._e2e("publish_key_packages", args)

    # -- group ----------------------------------------------------------------

    async def _sync(self, main: str, on: bool, force: bool = False) -> bool:
        """Join from a waiting welcome, apply missed commits and (while on) add the owner's and our
        devices that should be in and remove ones that are gone. Creates the group if nobody has yet.
        False if we're not in it yet. Call with the lock held."""
        d, g, now = self._device, _gid(main), time.time()
        # A new generation means the owner started the group afresh: drop our old copy.
        try:
            st = await self.chat_state(main)
        except Exception:
            st = None
        if st:
            gen = int(st.get("generation") or 0)
            gens = self._st.setdefault("gen", {})
            if int(gens.get(main, 0)) != gen:
                if d.has_group(g):
                    d.delete_group(g)
                    logger.info("bluechatbox e2e: encryption was restarted; joining the new group")
                self._st["joined"].pop(main, None)
                self._synced.pop(main, None)
                gens[main] = gen
        last = self._synced.get(main) or {"commits": 0.0, "roster": 0.0}
        for attempt in range(2):
            if not await self._join_or_create(main, on):
                return False
            if force or now - last["commits"] > 3 or attempt:
                if not await self._apply_commits(main):
                    continue  # our own group clashed with the real one: dropped, join from the welcome
                last["commits"] = now
            break
        else:
            return False
        if on and (force or now - last["roster"] > 60):
            await self._reconcile(main)
            last["roster"] = now
        self._synced[main] = last
        return True

    async def _join_or_create(self, main: str, on: bool) -> bool:
        """In the group: joined from a waiting welcome, or created by us if nobody has yet."""
        d, g = self._device, _gid(main)
        if not d.has_group(g):
            r = await self._e2e("welcomes", {"device_id": self._st["device_id"]})
            for w in (r if isinstance(r, list) else (r or {}).get("welcomes") or []):
                if w.get("group_chat_id") != main:
                    continue
                try:
                    d.join(_unb64(w["welcome"]))
                    self._st["joined"][main] = int(w.get("epoch") or 0) + 1
                except Exception:
                    pass  # a welcome to an older version of the group
                try:
                    await self._e2e("ack_welcome", {"id": w["id"]})
                except Exception:
                    pass
        if not d.has_group(g):
            r = await self._e2e("epoch", {"chat_id": main})
            epoch = int((r or {}).get("epoch", 0) if isinstance(r, dict) else (r or 0))
            if epoch > 0 or not on:
                return False  # someone else made it: we wait to be added
            d.create_group(g)
            self._st["joined"][main] = 0
            self._st.setdefault("created", {})[main] = True
        return True

    def _drop_own_group(self, main: str) -> bool:
        """A group we created ourselves that another member's group won over (both started it at
        once, right after the owner switched encryption on): drop ours. True if dropped."""
        created = self._st.setdefault("created", {})
        d, g = self._device, _gid(main)
        # Also a group we made at epoch 0 and never moved on from (state saved before this rule existed).
        fresh_own = self._st["joined"].get(main) == 0 and d.has_group(g) and int(d.epoch(g)) == 0
        if not created.get(main) and not fresh_own:
            return False
        if d.has_group(g):
            d.delete_group(g)
        created.pop(main, None)
        self._st["joined"].pop(main, None)
        logger.info("bluechatbox e2e: the owner's app started the encrypted chat at the same time; joining theirs")
        return True

    async def _apply_commits(self, main: str) -> bool:
        """Commits we missed, in order. False if our own group turned out not to be the real one
        (it was dropped; the caller joins from the welcome)."""
        d, g = self._device, _gid(main)
        while True:
            r = await self._e2e("commits_since", {"chat_id": main, "from_epoch": int(d.epoch(g))})
            commits = r if isinstance(r, list) else (r or {}).get("commits") or []
            if not commits:
                return True
            for c in commits:
                if int(c["epoch"]) == int(d.epoch(g)):
                    try:
                        d.process(g, _unb64(c["commit"]))
                    except Exception:
                        if self._drop_own_group(main):
                            return False
                        raise
                    self._st.setdefault("created", {}).pop(main, None)  # someone else's commit applied: it's the real group
            if len(commits) < 500:
                return True

    async def _reconcile(self, main: str) -> None:
        d, g = self._device, _gid(main)
        owner = self.state.get("owner_user_id")
        if not owner:
            return
        want: List[Dict[str, str]] = []
        for u in (owner, self._st["user_id"]):
            r = await self._e2e("devices", {"user_id": u}) or {}
            for x in r.get("devices") or []:
                want.append({"user": u, "device": x["device_id"]})
        ident = lambda m: f"{m['user']}/{m['device']}"
        me = f"{self._st['user_id']}/{self._st['device_id']}"
        for _ in range(3):
            have = {bytes(m).decode() for m in d.members(g)}
            want_ids = {ident(m) for m in want}
            missing = [m for m in want if ident(m) not in have]
            gone = [i for i in have if i not in want_ids and i != me]
            if not missing and not gone:
                return
            adds = []
            for m in missing:
                try:
                    r = await self._e2e("claim_key_package", {"user_id": m["user"], "device_id": m["device"]})
                    kp = r.get("key_package") if isinstance(r, dict) else r
                    adds.append((m, _unb64(str(kp))))
                except Exception:
                    pass  # no key package left: added once it publishes more
            if not adds and not gone:
                return
            epoch = int(d.epoch(g))
            c = d.change_members(g, [kp for _, kp in adds], [i.encode() for i in gone])
            welcome = _b64(c.welcome) if c.welcome else None
            args: Dict[str, Any] = {"chat_id": main, "device_id": self._st["device_id"], "epoch": epoch, "commit": _b64(c.commit)}
            if welcome:
                args["welcomes"] = [{"user_id": m["user"], "device_id": m["device"], "welcome": welcome} for m, _ in adds]
            try:
                await self._e2e("submit_commit", args)
                d.apply_pending_commit(g)
                self._st.setdefault("created", {}).pop(main, None)
                logger.info("bluechatbox e2e: %d device(s) added, %d removed", len(adds), len(gone))
                if adds and self.on_devices_added:
                    try:
                        self.on_devices_added()
                    except Exception:
                        pass
                return
            except Exception as e:
                d.clear_pending_commit(g)
                if "mls_epoch_conflict" not in str(e):
                    raise
                if not await self._apply_commits(main):  # someone else committed first: take theirs, try again
                    return  # our own group lost: dropped; the next sync joins from the welcome

    # -- messages -------------------------------------------------------------

    async def _encrypt(self, chat_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        s = await self.chat_state(chat_id)
        if not s.get("on") or not s.get("group_chat_id"):
            raise RuntimeError("This chat isn't encrypted")
        main = s["group_chat_id"]
        async with self._lock:
            try:
                await self._load()
                if not await self._sync(main, True):
                    raise RuntimeError(
                        "This agent hasn't been added to the encrypted chat yet: open the chat in BlueChatBox "
                        "so your app can add it, then try again."
                    )
                g = _gid(main)
                epoch = int(self._device.epoch(g))
                msg = _b64(self._device.encrypt(g, json.dumps({"chat_id": chat_id, **body}).encode()))
                return {"epoch": epoch, "msg": msg}
            finally:
                self._save()

    async def _decrypt_result(self, r: Any, chat_hint: Optional[str] = None) -> None:
        items: List[tuple] = []

        def walk(x: Any, chat: Optional[str]) -> None:
            if isinstance(x, list):
                for y in x:
                    walk(y, chat)
                return
            if not isinstance(x, dict):
                return
            here = x["chat_id"] if isinstance(x.get("chat_id"), str) else chat
            e = x.get("e2e")
            if (x.get("id") or x.get("message_id")) and isinstance(e, dict) and isinstance(e.get("msg"), str):
                if here:
                    items.append((x, here))
                return
            for v in x.values():
                walk(v, here)

        walk(r, chat_hint)
        if not items:
            return
        need = []
        for o, chat in items:
            p = self._plain.get(_key_of(str(o.get("id") or o.get("message_id")), o["e2e"]["msg"]))
            if p:
                self._show(o, p)
            else:
                need.append((o, chat))
        if not need:
            return
        need.sort(key=lambda it: it[0].get("seq") or 0)
        by_main: Dict[str, list] = {}
        for o, chat in need:
            try:
                s = await self.chat_state(chat)
            except Exception:
                s = {}
            if not s.get("group_chat_id"):
                self._show(o, {"chat_id": chat, "text": None, "failed": "unreadable", "at": time.time()})
                continue
            by_main.setdefault(s["group_chat_id"], []).append((o, chat))
        async with self._lock:
            try:
                await self._load()
                for main, lst in by_main.items():
                    hiccup = False  # a server hiccup isn't a verdict: tried again on the next read
                    try:
                        in_group = await self._sync(main, False)
                    except Exception:
                        hiccup, in_group = True, False
                    g = _gid(main)
                    for o, chat in lst:
                        mid = str(o.get("id") or o.get("message_id"))
                        key = _key_of(mid, o["e2e"]["msg"])
                        known = self._plain.get(key)
                        if known:
                            self._show(o, known)
                            continue
                        try:
                            if not in_group:
                                raise RuntimeError("not in group")
                            if int(o["e2e"].get("epoch") or 0) > int(self._device.epoch(g)):
                                try:
                                    await self._sync(main, False, True)
                                except Exception:
                                    hiccup = True
                                    raise
                            got = self._device.process(g, _unb64(o["e2e"]["msg"]))
                            if got.kind != "app" or got.plaintext is None:
                                raise RuntimeError(str(got.kind))
                            body = json.loads(bytes(got.plaintext).decode())
                            if body.get("chat_id") and body["chat_id"] != chat:
                                raise RuntimeError("wrong chat")  # the server can't move a message unnoticed
                            files = [str(f) for f in o.get("e2e_files") or []]
                            atts = [
                                a for a in body.get("attachments") or []
                                if isinstance(a, dict) and str(a.get("id")) in files and a.get("key") and a.get("nonce") and a.get("sha256")
                            ]
                            if not atts:  # an encrypted edit carries only the new text: the post keeps its files
                                for k, v in self._plain.items():
                                    if k.startswith(f"{mid}:") and v.get("attachments"):
                                        atts = v["attachments"]
                                        break
                            extra = {k: body[k] for k in ("location", "meeting_point", "contact") if k in body}
                            p: Dict[str, Any] = {"chat_id": chat, "text": str(body.get("text") or ""), "reply_to": body.get("reply_to"), "at": time.time()}
                            if body.get("buttons"):
                                p["buttons"] = body["buttons"]
                            if atts:
                                p["attachments"] = atts
                            if extra:
                                p["extra"] = extra
                        except Exception:
                            joined = self._st["joined"].get(main)
                            before = joined is None or int(o["e2e"].get("epoch") or 0) < int(joined)
                            p = {"chat_id": chat, "text": None, "at": time.time(), "failed": "before_device" if before else "unreadable"}
                            if hiccup:
                                p["failed"] = "unreadable"
                                self._show(o, p)
                                continue
                        self._keep(key, p)
                        self._show(o, p)
            finally:
                self._save()

    def _show(self, o: Dict[str, Any], p: Dict[str, Any]) -> None:
        text = p.get("text")
        o["content"] = text if text is not None else (BEFORE_DEVICE if p.get("failed") == "before_device" else PLACEHOLDER)
        # Files become the usual content tokens, with stand-in links that file_for() serves.
        for a in p.get("attachments") or []:
            url = f"{FILE_LINK}{p['chat_id']}/{a['id']}"
            self._files[url] = {"chat": p["chat_id"], "a": a, "mid": str(o.get("id") or o.get("message_id") or "")}
            frag = f"#w={a['width']}&h={a['height']}" if a.get("width") and a.get("height") else ""
            if a.get("kind") == "image":
                token = f"![image]({url}{frag})"
            else:
                name = re.sub(r"[\]|]", "_", str(a.get("name") or "file"))
                token = f"[file:{name}|{int(a.get('size') or 0)}|{a.get('mime') or ''}]({url}{frag})"
            o["content"] = f"{o['content']}\n{token}" if o["content"] else token
        if p.get("reply_to") and not o.get("reply_to"):
            o["reply_to"] = p["reply_to"]
        if p.get("buttons") and not o.get("buttons"):
            o["buttons"] = p["buttons"]
        for k, v in (p.get("extra") or {}).items():
            if o.get(k) is None:
                o[k] = v
        o["e2e_plain"] = text is not None

    @staticmethod
    def is_file_link(url: str) -> bool:
        return str(url).startswith(FILE_LINK)

    async def file_for(self, url: str, max_bytes: int) -> Optional[Dict[str, Any]]:
        """The decrypted bytes behind a stand-in file link: {bytes, mime, name}; None for other links."""
        hit = self._files.get(str(url).split("#")[0])
        if not hit:
            return None
        a, chat, mid = hit["a"], hit["chat"], hit["mid"]
        if int(a.get("size") or 0) > max_bytes:
            raise ValueError("too large")
        if a.get("view_once") and mid:  # a view-once photo opens only once, through its message
            r = await self._e2e("open_view_once", {"message_id": mid})
        else:
            r = await self._e2e("file_url", {"chat_id": chat, "file_id": a["id"]})
        link = str(r.get("url") if isinstance(r, dict) else r)
        u = urlparse(link)
        if u.scheme != "https" or not (u.hostname or "").endswith(".supabase.co"):
            raise ValueError("unexpected file link")
        async with await _safe_client(link, timeout=60.0, follow_redirects=False) as http:
            sealed = await _read_bounded(http, link, max_bytes + 16, lambda code: f"download {code}", "too large")
        if base64.b64encode(hashlib.sha256(sealed).digest()).decode() != re.sub(r"\s+", "", a["sha256"]):
            raise ValueError("checksum mismatch")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        data = AESGCM(_unb64(a["key"])).decrypt(_unb64(a["nonce"]), sealed, None)
        return {"bytes": data, "mime": a.get("mime"), "name": a.get("name")}

    async def _send_encrypted(self, args: Dict[str, Any], timeout: float) -> Any:
        body: Dict[str, Any] = {"text": str(args.get("content") or ""), "reply_to": args.get("reply_to")}
        if args.get("buttons"):
            body["buttons"] = args["buttons"]
        if args.get("task"):
            body["task"] = args["task"]
        e = await self._encrypt(args["chat_id"], body)
        if args.get("buttons"):
            e = {**e, "buttons_meta": {"count": len(args["buttons"])}}
        out: Dict[str, Any] = {"chat_id": args["chat_id"], "e2e": e}
        for k in ("reply_to", "agent_name", "streaming"):
            if args.get(k) is not None:
                out[k] = args[k]
        r = await self.c.call_raw("send_message", out, timeout=timeout)
        mid = _message_id(r)
        if mid:
            self._sent_chat[mid] = args["chat_id"]
            self._keep(_key_of(mid, e["msg"]), {"chat_id": args["chat_id"], "text": body["text"], "reply_to": args.get("reply_to"), "at": time.time()})
            self._save_soon()
        return r

    async def _edit_encrypted(self, chat_id: str, args: Dict[str, Any], timeout: float) -> Any:
        body: Dict[str, Any] = {"text": str(args.get("content") or "")}
        if args.get("task"):
            body["task"] = args["task"]
        e = await self._encrypt(chat_id, body)
        out: Dict[str, Any] = {"message_id": args["message_id"], "e2e": e}
        for k in ("streaming", "streaming_done"):
            if args.get(k) is not None:
                out[k] = args[k]
        r = await self.c.call_raw("edit_message", out, timeout=timeout)
        mid = str(args["message_id"])
        atts = next((v["attachments"] for k, v in self._plain.items() if k.startswith(f"{mid}:") and v.get("attachments")), None)
        p: Dict[str, Any] = {"chat_id": chat_id, "text": body["text"], "at": time.time()}
        if atts:
            p["attachments"] = atts
        self._keep(_key_of(mid, e["msg"]), p)
        self._save_soon()
        return r

    async def _send_file_encrypted(self, args: Dict[str, Any], timeout: float) -> Any:
        name = str(args.get("filename") or "")
        mime = str(args.get("mime_type") or "")
        if args.get("data_base64"):
            data = base64.b64decode(re.sub(r"^data:[^,]*,", "", str(args["data_base64"])))
        else:
            u = urlparse(str(args.get("url") or ""))
            if u.scheme != "https":
                raise ValueError("Only https links can be sent")
            too_big = "The file is over 20 MB; encrypted chats take up to 20 MB per file"
            headers: Dict[str, str] = {}
            async with await _safe_client(str(args["url"]), timeout=60.0, follow_redirects=True, max_redirects=3) as http:
                data = await _read_bounded(
                    http, str(args["url"]), MAX_FILE - 16, lambda code: f"Couldn't download the file ({code})", too_big, headers
                )
            mime = mime or (headers.get("content-type") or "").split(";")[0].strip()
            name = name or (u.path.rsplit("/", 1)[-1] or "file")
        if not data:
            raise ValueError("The file is empty")
        if len(data) > MAX_FILE - 16:
            raise ValueError(f"File is {len(data) / 1048576:.1f} MB; encrypted chats take up to 20 MB per file")
        mime = _sniff(data) or mime or "application/octet-stream"
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key, nonce = os.urandom(32), os.urandom(12)
        sealed = AESGCM(key).encrypt(nonce, data, None)  # ciphertext with the 16-byte tag at the end
        up = await self._e2e("upload_file", {"chat_id": args["chat_id"], "data_base64": _b64(sealed)})
        fid = str((up or {}).get("file_id") or "")
        if not fid:
            raise RuntimeError("Upload failed")
        kind = _kind_of(mime)
        att: Dict[str, Any] = {
            "id": fid, "kind": kind, "name": name or ("image" if kind == "image" else "file"), "mime": mime, "size": len(data),
            "key": _b64(key), "nonce": _b64(nonce), "sha256": _b64(hashlib.sha256(sealed).digest()),
        }
        if kind == "image":
            att.update(_image_size(data))
        text = str(args.get("caption") or "")
        e = await self._encrypt(args["chat_id"], {"text": text, "reply_to": None, "attachments": [att]})
        out: Dict[str, Any] = {"chat_id": args["chat_id"], "e2e": {**e, "files": [fid]}}
        if args.get("agent_name"):
            out["agent_name"] = args["agent_name"]
        r = await self.c.call_raw("send_message", out, timeout=timeout)
        mid = _message_id(r)
        if mid:
            self._keep(_key_of(mid, e["msg"]), {"chat_id": args["chat_id"], "text": text, "attachments": [att], "at": time.time()})
            self._save_soon()
        return r

    def _save_soon(self) -> None:
        """Saved copies of what we sent: written now if nothing holds the state, else with the next save."""
        if not self._lock.locked():
            try:
                self._save()
            except Exception as e:
                logger.debug("bluechatbox e2e: save: %s", e)

    # -- titles (side chats) --------------------------------------------------

    async def _enc_title(self, body: Dict[str, Any]) -> Dict[str, Any]:
        main = self.owner_chat
        e = await self._encrypt(main, body)
        self._keep(_title_key(e["msg"]), {"chat_id": main, "text": str(body.get("title") or ""), "at": time.time()})
        self._save_soon()
        return e

    async def _decrypt_titles(self, r: Any) -> None:
        items: List[Dict[str, Any]] = []

        def walk(x: Any) -> None:
            if isinstance(x, list):
                for y in x:
                    walk(y)
                return
            if not isinstance(x, dict):
                return
            t = x.get("title_e2e")
            if isinstance(t, dict) and isinstance(t.get("msg"), str):
                items.append(x)
            for k, v in x.items():
                if k != "title_e2e":
                    walk(v)

        walk(r)
        if not items or not self.owner_chat:
            return
        try:
            main = (await self.chat_state(self.owner_chat)).get("group_chat_id")
        except Exception:
            main = None
        async with self._lock:
            try:
                await self._load()
                synced = False
                for o in items:
                    key = _title_key(o["title_e2e"]["msg"])
                    p = self._plain.get(key)
                    if not p and main:
                        try:
                            if not synced:
                                synced = True
                                await self._sync(main, False)
                            g = _gid(main)
                            if int(o["title_e2e"].get("epoch") or 0) > int(self._device.epoch(g)):
                                await self._sync(main, False, True)
                            got = self._device.process(g, _unb64(o["title_e2e"]["msg"]))
                            body = json.loads(bytes(got.plaintext).decode())
                            if got.kind != "app" or body.get("chat_id") != main:
                                raise RuntimeError("not this pair's")
                            p = {"chat_id": main, "text": str(body.get("title") or ""), "at": time.time()}
                        except Exception:
                            p = {"chat_id": main, "text": None, "failed": "unreadable", "at": time.time()}
                        self._keep(key, p)
                    if p and p.get("text") is not None and not o.get("title"):
                        o["title"] = p["text"]
            finally:
                self._save()

    async def _on_for_send(self, chat_id: str) -> bool:
        """On or off for a send, always asked fresh (a cached "off" must not let anything go out plain right
        after the owner switches on). If the server can't say: an old "on" leads to the encrypted path, which
        needs the server too, so it fails; an old "off" is never leave to send plain, so it's refused."""
        try:
            return bool((await self.chat_state(chat_id, fresh=True)).get("on"))
        except Exception as e:
            last = self._known_on.get(chat_id)
            if last is None:
                last = (self._st.get("on") or {}).get(chat_id)
            if last is True:
                return True
            raise RuntimeError(
                f"Couldn't check whether this chat is end-to-end encrypted, so nothing was sent. Try again in a moment. ({e})"
            ) from e

    def forget(self) -> None:
        """Drop every remembered on/off (on each switch event), so the next send asks the server."""
        self._states.clear()

    async def _pair_on(self) -> bool:
        if not self.owner_chat:
            return False
        return await self._on_for_send(self.owner_chat)

    async def _titled(self, tool: str, args: Dict[str, Any], encrypted, timeout: float) -> Any:
        """Plain first; while the pair is encrypted (or the server says so), the encrypted form."""
        if await self._pair_on():
            return await encrypted()
        try:
            return await self.c.call_raw(tool, args, timeout=timeout)
        except Exception as e:
            if not re.search(r"end-to-end encrypted|must be too|encrypted", str(e), re.I):
                raise
            self._states.pop(self.owner_chat, None)
            return await encrypted()

    async def _new_chat_encrypted(self, args: Dict[str, Any], timeout: float) -> Any:
        rest = {k: v for k, v in args.items() if k not in ("title", "first_message")}
        rest["title_e2e"] = await self._enc_title({"title": str(args.get("title") or "")})
        r = await self.c.call_raw("new_chat", rest, timeout=timeout)
        cid = str((r or {}).get("chat_id") or "")
        if cid and args.get("first_message"):  # the opening message goes as the new chat's first encrypted post
            try:
                await self._send_encrypted({"chat_id": cid, "content": str(args["first_message"])}, timeout)
            except Exception as e:
                logger.warning("bluechatbox e2e: first message of the new chat: %s", e)
        return r

    # -- the hook -------------------------------------------------------------

    @staticmethod
    def _refused(e: Exception) -> bool:
        return bool(re.search(r"end-to-end encrypted", str(e), re.I))

    async def _not_ready(self, tool: str, args: Dict[str, Any], timeout: float) -> Any:
        """Before encryption is ready: anything sent to a chat that's encrypted (by the server's answer, or
        by the last answer saved here when the server can't say) is refused instead of going out plain."""
        if tool not in _SENDS or not self.owner_chat or args.get("e2e") or args.get("title_e2e"):
            return await self.c.call_raw(tool, args, timeout=timeout)
        chat = str(args.get("chat_id") or self.owner_chat)  # edits, new side chats, jobs: the owner's switch
        try:
            on: Optional[bool] = bool((await self.chat_state(chat, fresh=True)).get("on"))
        except Exception as e:
            on = self._known_on.get(chat)
            if on is None:
                on = (self._st.get("on") or {}).get(chat)
            if on is None:
                on = _saved_on(self.dir, chat)
            if on is not True:
                raise RuntimeError(
                    f"Couldn't check whether this chat is end-to-end encrypted, so nothing was sent. Try again in a moment. ({e})"
                ) from e
        if on:
            raise RuntimeError(
                "This chat is end-to-end encrypted, but encryption isn't ready on this computer yet, so nothing was sent. Try again in a minute."
            )
        return await self.c.call_raw(tool, args, timeout=timeout)

    async def call(self, tool: str, args: Dict[str, Any], timeout: float) -> Any:
        """Every MCP tool call goes through here (before encryption is ready, through _not_ready)."""
        if not self.active:
            return await self._not_ready(tool, args, timeout)
        c = self.c
        if tool in ("send_message", "send_file") and args.get("chat_id") and not args.get("e2e"):
            enc = self._send_encrypted if tool == "send_message" else self._send_file_encrypted
            if await self._on_for_send(args["chat_id"]):
                return await enc(args, timeout)
            try:
                r = await c.call_raw(tool, args, timeout=timeout)
                mid = _message_id(r)
                if mid:  # so a later edit knows which chat it's in
                    self._sent_chat[mid] = str(args["chat_id"])
                return r
            except Exception as e:
                if not self._refused(e):  # switched on between the check and the send
                    raise
                self._states.pop(args["chat_id"], None)
                return await enc(args, timeout)
        if tool == "edit_message" and args.get("message_id") and not args.get("e2e"):
            mid = str(args["message_id"])
            chat = self._sent_chat.get(mid) or next((v["chat_id"] for k, v in self._plain.items() if k.startswith(f"{mid}:")), None)
            if not chat:
                # Which chat isn't known (a message from before a restart): one switch covers every chat with
                # the agent, so the owner's answer decides; while it's on, the edit is refused.
                if await self._pair_on():
                    raise RuntimeError(
                        "Couldn't tell which chat this message is in while end-to-end encryption is on, so the edit wasn't sent."
                    )
                return await c.call_raw(tool, args, timeout=timeout)
            if await self._on_for_send(chat):
                return await self._edit_encrypted(chat, args, timeout)
            return await c.call_raw(tool, args, timeout=timeout)
        if tool == "new_chat":
            return await self._titled(tool, args, lambda: self._new_chat_encrypted(args, timeout), timeout)
        if tool == "set_chat_title" and args.get("chat_id"):
            async def enc_title():
                rest = {k: v for k, v in args.items() if k != "title"}
                rest["title_e2e"] = await self._enc_title({"title": str(args.get("title") or "")})
                return await c.call_raw(tool, rest, timeout=timeout)

            return await self._titled(tool, args, enc_title, timeout)
        if tool in ("read_messages", "wait_for_messages", "list_owner_chats"):
            r = await c.call_raw(tool, args, timeout=timeout)
            try:
                await self._decrypt_result(r, args.get("chat_id"))
                await self._decrypt_titles(r)
            except Exception as e:
                logger.warning("bluechatbox e2e: couldn't decrypt: %s", e)
            return r
        return await c.call_raw(tool, args, timeout=timeout)


async def _read_bounded(
    http: Any, url: str, limit: int, status_msg: Callable[[int], str], big_msg: str, headers: Optional[Dict[str, str]] = None
) -> bytes:
    """GET url, reading at most limit bytes: refuses a larger Content-Length at once, and stops reading past the limit."""
    async with http.stream("GET", url) as res:
        if res.status_code != 200:
            raise ValueError(status_msg(res.status_code))
        if headers is not None:
            headers.update({k.lower(): v for k, v in res.headers.items()})
        try:
            if int(res.headers.get("content-length") or 0) > limit:
                raise ValueError(big_msg)
        except (TypeError, ValueError) as e:
            if str(e) == big_msg:
                raise
        buf = bytearray()
        async for chunk in res.aiter_bytes():
            buf += chunk
            if len(buf) > limit:
                raise ValueError(big_msg)
        return bytes(buf)


def _message_id(r: Any) -> Optional[str]:
    if not isinstance(r, dict):
        return None
    m = r.get("message")
    mid = (m.get("id") if isinstance(m, dict) else None) or r.get("message_id") or r.get("id")
    return str(mid) if mid else None
