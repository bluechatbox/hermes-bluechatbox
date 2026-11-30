"""BlueChatBox platform adapter for Hermes Agent.

Your Hermes agent gets its own BlueChatBox account (an "Assistant" agent). You approve it from
your phone, and it becomes your contact: you chat with it 1-1 in the BlueChatBox app on iPhone,
Android, Mac or the web, with photos, files and voice notes in both directions.

Network: the adapter only talks to the BlueChatBox server it signed up with
(https://bluechatbox.com by default): its MCP endpoint (/mcp), its token endpoint
(/agent/token), and BlueChatBox's own file storage to download attachments you send.

Set up with ``hermes bluechatbox connect``; see README.md.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import httpx

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
    cache_media_bytes,
)

from .client import (
    DEFAULT_BASE,
    BcbAuthError,
    BcbClient,
    BcbError,
    is_connected_state,
    load_state,
    save_state,
    state_dir,
)

logger = logging.getLogger(__name__)

PLATFORM = "bluechatbox"
# BlueChatBox accepts up to 4,000 characters per message; leave room for the split.
MAX_MESSAGE_LENGTH = 3900
MAX_OUT_BYTES = 10 * 1024 * 1024  # send_file data_base64 limit
DEFAULT_MAX_IN_BYTES = 16 * 1024 * 1024
POLL_SECONDS = 25
RECONNECT_BACKOFF = [1, 2, 5, 10, 30, 60]

# Attachments arrive inside the message text as tokens:
#   images  ![image](URL#w=..&h=..)
#   files   [file:NAME|BYTES|MIME](URL)
_IMG = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)")
_FILE = re.compile(r"\[file:([^\]|]*)\|(\d+)\|([^\]]*)\]\((https?://[^)\s]+)\)")


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------


def split_text(text: str, limit: int = MAX_MESSAGE_LENGTH) -> List[str]:
    """Split a long reply at a paragraph, line or space where possible."""
    out: List[str] = []
    rest = text.strip()
    while len(rest) > limit:
        cut = rest.rfind("\n\n", 0, limit)
        if cut < limit * 0.5:
            cut = rest.rfind("\n", 0, limit)
        if cut < limit * 0.5:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit * 0.5:
            cut = limit
        out.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        out.append(rest)
    return out


def bcb_bullets(text: str) -> str:
    """Fit Markdown to BlueChatBox (outside code blocks): "- " lists become "• ", **bold** becomes *bold*."""
    in_code = False
    lines = []
    for line in text.split("\n"):
        if re.match(r"^\s*```", line):
            in_code = not in_code
        elif not in_code:
            line = re.sub(r"^(\s*)[-*] (?=\S)", r"\1• ", line)
            # BlueChatBox bold is *one* star; models often write **two**.
            line = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"*\1*", line)
            line = re.sub(r"__(?=\S)(.+?)(?<=\S)__", r"_\1_", line)
        lines.append(line)
    return "\n".join(lines)


def parse_attachments(content: str) -> Tuple[str, List[Dict[str, Any]]]:
    items: List[Dict[str, Any]] = []

    def _file(m: re.Match) -> str:
        items.append({"kind": "file", "name": m.group(1), "bytes": int(m.group(2)), "mime": m.group(3) or "", "url": m.group(4)})
        return ""

    def _img(m: re.Match) -> str:
        items.append({"kind": "image", "name": "", "bytes": 0, "mime": "", "url": m.group(1)})
        return ""

    text = _FILE.sub(_file, content)
    text = _IMG.sub(_img, text)
    return text.strip(), items


def is_allowed_attachment_url(raw: str, base: str = DEFAULT_BASE) -> bool:
    """Only download from BlueChatBox's own storage, so a link in a message can't make us fetch anything else."""
    try:
        u = urlparse(raw)
    except ValueError:
        return False
    if u.scheme != "https" or u.username or u.password or (u.port not in (None, 443)):
        return False
    host = (u.hostname or "").lower()
    if "." not in host or re.fullmatch(r"[\d.]+", host) or ":" in host:
        return False
    base_host = (urlparse(base).hostname or "").lower()
    is_bcb = host == "bluechatbox.com" or host.endswith(".bluechatbox.com") or (base_host and host == base_host)
    is_storage = host.endswith(".supabase.co") and u.path.startswith("/storage/v1/")
    return bool(is_bcb or is_storage)


def _safe_name(name: str, mime: str = "") -> str:
    n = re.sub(r"[^\w.\- ]+", "_", os.path.basename(name or "")).lstrip(".").strip()[:80] or "file"
    if not os.path.splitext(n)[1] and mime:
        ext = mimetypes.guess_extension(mime) or ""
        n += ext
    return n


def _message_id(result: Any) -> Optional[str]:
    if isinstance(result, dict):
        msg = result.get("message")
        if isinstance(msg, dict) and msg.get("id"):
            return str(msg["id"])
        if result.get("id"):
            return str(result["id"])
    return None


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class BlueChatBoxAdapter(BasePlatformAdapter):
    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH
    splits_long_messages = True

    def __init__(self, config: PlatformConfig):
        super().__init__(config=config, platform=Platform(PLATFORM))
        self._state: Optional[Dict[str, Any]] = None
        self._client: Optional[BcbClient] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._cursor: Dict[str, int] = {}
        self._seen: Dict[str, float] = {}
        self._seq_by_id: Dict[str, int] = {}
        self._dl = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=15.0), follow_redirects=False)

    # -- lifecycle ----------------------------------------------------------

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        state = load_state()
        if not is_connected_state(state):
            logger.warning("[%s] Not connected yet. Run: hermes bluechatbox connect", self.name)
            self._set_fatal_error(
                "bluechatbox_not_connected",
                "BlueChatBox is not connected. Run: hermes bluechatbox connect",
                retryable=False,
            )
            return False
        self._state = state
        self._client = BcbClient(state, persist=self._save)
        try:
            who = await self._client.call("whoami")
        except BcbAuthError as e:
            self._set_fatal_error("bluechatbox_auth", str(e), retryable=False)
            return False
        except Exception as e:
            logger.warning("[%s] Could not reach BlueChatBox: %s", self.name, e)
            return False
        owner = (who or {}).get("owner") or {}
        if owner.get("user_id") and owner["user_id"] != state.get("owner_user_id"):
            logger.warning("[%s] Owner changed on BlueChatBox; using %s", self.name, owner["user_id"])
            state["owner_user_id"] = owner["user_id"]
            self._save(state)
        self._cursor = {k: int(v) for k, v in (state.get("cursor") or {}).items()}
        if not self._cursor:
            await self._prime_cursor()
        self._running = True
        self._poll_task = asyncio.create_task(self._poll_loop())
        self._mark_connected()
        logger.info("[%s] Connected as %s", self.name, state.get("agent_name") or "agent")
        return True

    async def disconnect(self) -> None:
        self._running = False
        self._mark_disconnected()
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):
                pass
            self._poll_task = None
        if self._client:
            await self._client.aclose()
            self._client = None
        await self._dl.aclose()

    def _save(self, state: Dict[str, Any]) -> None:
        try:
            save_state(state)
        except OSError as e:
            logger.warning("[%s] Could not save state: %s", self.name, e)

    # -- inbound ------------------------------------------------------------

    async def _prime_cursor(self) -> None:
        """Start from now: don't answer messages sent before the agent was connected."""
        try:
            r = await self._client.call("wait_for_messages", {"timeout_seconds": 1}, timeout=30)
            for m in (r or {}).get("messages") or []:
                cid = m.get("chat_id")
                if cid:
                    self._cursor[cid] = max(self._cursor.get(cid, 0), int(m.get("seq") or 0))
        except Exception as e:
            logger.debug("[%s] prime failed: %s", self.name, e)
        self._persist_cursor()

    async def _poll_loop(self) -> None:
        backoff = 0
        while self._running:
            try:
                r = await self._client.call(
                    "wait_for_messages",
                    {"after_seq_by_chat": self._cursor, "timeout_seconds": POLL_SECONDS},
                    timeout=POLL_SECONDS + 35,
                )
                backoff = 0
                for m in (r or {}).get("messages") or []:
                    await self._on_message(m)
            except asyncio.CancelledError:
                return
            except BcbAuthError as e:
                logger.error("[%s] %s", self.name, e)
                self._set_fatal_error("bluechatbox_auth", str(e), retryable=False)
                await self._notify_fatal_error()
                return
            except Exception as e:
                if not self._running:
                    return
                delay = RECONNECT_BACKOFF[min(backoff, len(RECONNECT_BACKOFF) - 1)]
                backoff += 1
                logger.warning("[%s] Poll error (%s); retrying in %ds", self.name, e, delay)
                await asyncio.sleep(delay)

    def _persist_cursor(self) -> None:
        if not self._state:
            return
        self._state["cursor"] = dict(self._cursor)
        self._save(self._state)

    async def _on_message(self, m: Dict[str, Any]) -> None:
        s = self._state or {}
        cid = str(m.get("chat_id") or "")
        seq = int(m.get("seq") or 0)
        mid = str(m.get("id") or f"{cid}:{seq}")
        if cid:
            self._cursor[cid] = max(self._cursor.get(cid, 0), seq)
        if mid in self._seen:
            return
        self._seen[mid] = time.time()
        if len(self._seen) > 2000:
            self._seen = dict(list(self._seen.items())[-1000:])
        self._seq_by_id[mid] = seq
        if len(self._seq_by_id) > 2000:
            self._seq_by_id = dict(list(self._seq_by_id.items())[-1000:])

        sender = m.get("sender") or {}
        sid = str(sender.get("user_id") or "")
        # An Assistant agent only hears from its owner, in the owner chat. Anything else is ignored.
        if cid != s.get("owner_chat_id") or not sid or sid != s.get("owner_user_id") or sender.get("is_agent"):
            self._persist_cursor()
            return

        text, items = parse_attachments(str(m.get("content") or ""))
        if not text and not items:
            self._persist_cursor()
            return

        media_urls: List[str] = []
        media_types: List[str] = []
        kinds: List[str] = []
        problems: List[str] = []
        for a in items:
            cached, problem = await self._download(a)
            if cached:
                media_urls.append(cached.path)
                media_types.append(cached.media_type)
                kinds.append(cached.kind)
            else:
                problems.append(problem)
        if problems:
            try:
                await self._send_text(cid, "I couldn't open: " + "; ".join(problems) + ".", mid)
            except Exception:
                pass
        if not text and not media_urls:
            self._persist_cursor()
            return

        if "audio" in kinds:
            mtype = MessageType.VOICE
        elif "image" in kinds:
            mtype = MessageType.PHOTO
        elif "video" in kinds:
            mtype = MessageType.VIDEO
        elif kinds:
            mtype = MessageType.DOCUMENT
        else:
            mtype = MessageType.TEXT

        reply_id = m.get("reply_to")
        reply_text, reply_author, reply_is_own = None, None, False
        if reply_id:
            reply_text, reply_author, reply_is_own = await self._lookup(cid, str(reply_id))

        source = self.build_source(
            chat_id=cid,
            chat_name=s.get("owner_name") or "BlueChatBox",
            chat_type="dm",
            user_id=sid,
            user_name=sender.get("name") or s.get("owner_name"),
            message_id=mid,
        )
        try:
            ts = datetime.fromisoformat(str(m.get("created_at")).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            ts = datetime.now(tz=timezone.utc)
        event = MessageEvent(
            text=text,
            message_type=mtype,
            source=source,
            raw_message=m,
            message_id=mid,
            media_urls=media_urls,
            media_types=media_types,
            reply_to_message_id=str(reply_id) if reply_id else None,
            reply_to_text=reply_text,
            reply_to_author_name=reply_author,
            reply_to_is_own_message=reply_is_own,
            metadata={"bluechatbox_seq": seq},
            timestamp=ts,
        )
        await self.handle_message(event)
        # Hermes keeps its own record of interrupted turns and resumes them after a restart, so the
        # read position moves past a message as soon as Hermes has it.
        self._persist_cursor()

    async def _lookup(self, cid: str, message_id: str) -> Tuple[Optional[str], Optional[str], bool]:
        """Text of the message your owner replied to (BlueChatBox sends only its id)."""
        try:
            r = await self._client.call("read_messages", {"chat_id": cid, "limit": 100})
        except Exception:
            return None, None, False
        for x in (r or {}).get("messages") or []:
            if str(x.get("id")) == message_id:
                body, items = parse_attachments(str(x.get("content") or ""))
                body = re.sub(r"\s+", " ", body).strip()
                if not body:
                    body = "a photo or file" if items else ""
                if len(body) > 300:
                    body = body[:300] + "…"
                return body or None, x.get("author"), bool(x.get("is_ai"))
        return None, None, False

    async def _download(self, a: Dict[str, Any]):
        name = _safe_name(a.get("name") or ("image" if a["kind"] == "image" else "file"), a.get("mime", ""))
        try:
            from gateway.platforms.base import get_inbound_media_max_bytes

            limit = get_inbound_media_max_bytes() or DEFAULT_MAX_IN_BYTES
        except Exception:
            limit = DEFAULT_MAX_IN_BYTES
        mb = round(limit / 1048576)
        if a.get("bytes") and a["bytes"] > limit:
            return None, f"{name} is over {mb} MB"
        if not is_allowed_attachment_url(a["url"], (self._state or {}).get("base_url") or DEFAULT_BASE):
            return None, f"{name} could not be downloaded"
        try:
            async with self._dl.stream("GET", a["url"], headers={"User-Agent": "hermes-bluechatbox"}) as r:
                if r.status_code != 200:
                    return None, f"{name} could not be downloaded"
                if int(r.headers.get("content-length") or 0) > limit:
                    return None, f"{name} is over {mb} MB"
                chunks, total = [], 0
                async for chunk in r.aiter_bytes():
                    total += len(chunk)
                    if total > limit:
                        return None, f"{name} is over {mb} MB"
                    chunks.append(chunk)
                mime = a.get("mime") or (r.headers.get("content-type") or "").split(";")[0].strip()
            kind = "image" if a["kind"] == "image" else None
            cached = cache_media_bytes(b"".join(chunks), filename=name, mime_type=mime, default_kind=kind)
            if not cached:
                return None, f"{name} could not be opened"
            return cached, ""
        except Exception as e:
            logger.debug("[%s] download failed: %s", self.name, e)
            return None, f"{name} could not be downloaded"

    # -- outbound -----------------------------------------------------------

    async def _reply_target(self, chat_id: str, reply_to: Optional[str]) -> Optional[str]:
        """Quote the owner's message only if they have written more since; in a 1-1 chat a reply to
        the latest message needs no quote."""
        if not reply_to:
            return None
        seq = self._seq_by_id.get(str(reply_to))
        if seq is None:
            return None
        try:
            r = await self._client.call("read_messages", {"chat_id": chat_id, "limit": 20})
        except Exception:
            return None
        for x in (r or {}).get("messages") or []:
            if int(x.get("seq") or 0) > seq and not x.get("is_ai"):
                return str(reply_to)
        return None

    async def _send_one(self, chat_id: str, content: str, reply_to: Optional[str]) -> Any:
        args: Dict[str, Any] = {"chat_id": chat_id, "content": content}
        if reply_to:
            args["reply_to"] = reply_to
        try:
            return await self._client.call("send_message", args)
        except BcbError as e:
            if reply_to and re.search(r"isn't in this chat|not in this chat|reply", str(e), re.I):
                args.pop("reply_to", None)
                return await self._client.call("send_message", args)
            raise

    async def _send_text(self, chat_id: str, content: str, reply_to: Optional[str] = None) -> Optional[str]:
        last = None
        for i, part in enumerate(split_text(bcb_bullets(content))):
            last = await self._send_one(chat_id, part, reply_to if i == 0 else None)
        return _message_id(last)

    def _target(self, chat_id: str) -> str:
        # An Assistant agent has one chat: its owner's. Any target means that chat.
        return (self._state or {}).get("owner_chat_id") or chat_id

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        if not self._client:
            return SendResult(success=False, error="BlueChatBox is not connected")
        if not content or not content.strip():
            return SendResult(success=True)
        chat_id = self._target(chat_id)
        try:
            target = await self._reply_target(chat_id, reply_to)
            mid = await self._send_text(chat_id, content, target)
            return SendResult(success=True, message_id=mid)
        except httpx.TransportError as e:
            return SendResult(success=False, error=str(e), retryable=True)
        except Exception as e:
            logger.warning("[%s] send failed: %s", self.name, e)
            return SendResult(success=False, error=str(e))

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        if self._client:
            try:
                await self._client.call("set_typing", {"chat_id": self._target(chat_id), "typing": True}, timeout=15)
            except Exception:
                pass

    async def stop_typing(self, chat_id: str) -> None:
        if self._client:
            try:
                await self._client.call("set_typing", {"chat_id": self._target(chat_id), "typing": False}, timeout=15)
            except Exception:
                pass

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": (self._state or {}).get("owner_name") or "BlueChatBox", "type": "dm"}

    # Files ---------------------------------------------------------------

    def _read_local(self, path: str) -> Tuple[str, str, Optional[str]]:
        real = Path(path.removeprefix("file://")).resolve()
        own = state_dir().resolve()
        if real == own or own in real.parents:
            raise BcbError("That file can't be sent.")
        if not real.is_file():
            raise BcbError(f"{real.name} is not a file")
        size = real.stat().st_size
        if size > MAX_OUT_BYTES:
            raise BcbError(f"{real.name} is {size / 1048576:.1f} MB; BlueChatBox accepts up to 10 MB per file")
        mime = mimetypes.guess_type(real.name)[0]
        return base64.b64encode(real.read_bytes()).decode(), real.name, mime

    async def _send_file(
        self, chat_id: str, src: str, caption: Optional[str] = None, file_name: Optional[str] = None
    ) -> SendResult:
        if not self._client:
            return SendResult(success=False, error="BlueChatBox is not connected")
        chat_id = self._target(chat_id)
        if caption:
            caption = bcb_bullets(caption)
        long_caption = None
        if caption and len(caption) > MAX_MESSAGE_LENGTH:
            long_caption, caption = caption, None
        try:
            args: Dict[str, Any] = {"chat_id": chat_id}
            if re.match(r"^https?://", src, re.I):
                args["url"] = src
            else:
                data, name, mime = self._read_local(src)
                args.update(data_base64=data, filename=file_name or name)
                if mime:
                    args["mime_type"] = mime
            if caption:
                args["caption"] = caption
            r = await self._client.call("send_file", args, timeout=120)
            if long_caption:
                await self._send_text(chat_id, long_caption)
            return SendResult(success=True, message_id=_message_id(r))
        except Exception as e:
            logger.warning("[%s] file send failed: %s", self.name, e)
            note = f"I couldn't send {file_name or os.path.basename(src)}: {str(e)[:150]}"
            try:
                await self._send_text(chat_id, f"{long_caption or caption}\n\n{note}" if (long_caption or caption) else note)
            except Exception:
                pass
            return SendResult(success=False, error=str(e))

    async def send_image(self, chat_id, image_url, caption=None, reply_to=None, metadata=None) -> SendResult:
        return await self._send_file(chat_id, image_url, caption)

    async def send_image_file(self, chat_id, image_path, caption=None, reply_to=None, metadata=None, **kwargs) -> SendResult:
        return await self._send_file(chat_id, image_path, caption)

    async def send_document(
        self, chat_id, file_path, caption=None, file_name=None, reply_to=None, metadata=None, **kwargs
    ) -> SendResult:
        return await self._send_file(chat_id, file_path, caption, file_name)

    async def send_voice(self, chat_id, audio_path, caption=None, reply_to=None, metadata=None, **kwargs) -> SendResult:
        return await self._send_file(chat_id, audio_path, caption)

    async def send_video(self, chat_id, video_path, caption=None, reply_to=None, metadata=None, **kwargs) -> SendResult:
        return await self._send_file(chat_id, video_path, caption)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def check_requirements() -> bool:
    return is_connected_state(load_state())


def validate_config(config) -> bool:
    return is_connected_state(load_state())


def is_connected(config) -> bool:
    return is_connected_state(load_state())


def _env_enablement() -> Optional[dict]:
    """Turn the platform on once ``hermes bluechatbox connect`` has finished."""
    s = load_state()
    if not is_connected_state(s):
        return None
    return {"home_channel": {"chat_id": s["owner_chat_id"], "name": s.get("owner_name") or "BlueChatBox"}}


async def _standalone_send(pconfig, chat_id: str, message: str, *, thread_id=None, media_files=None, force_document=False):
    """Deliver from cron or tools when the gateway isn't running in this process."""
    s = load_state()
    if not is_connected_state(s):
        return {"error": "BlueChatBox is not connected. Run: hermes bluechatbox connect"}
    client = BcbClient(s)
    try:
        target = s["owner_chat_id"]
        last = None
        for part in split_text(bcb_bullets(message or "")):
            last = await client.call("send_message", {"chat_id": target, "content": part})
        for path in media_files or []:
            p = Path(str(path)).resolve()
            if state_dir().resolve() in p.parents or not p.is_file() or p.stat().st_size > MAX_OUT_BYTES:
                continue
            last = await client.call(
                "send_file",
                {"chat_id": target, "data_base64": base64.b64encode(p.read_bytes()).decode(), "filename": p.name},
                timeout=120,
            )
        return {"success": True, "platform": PLATFORM, "chat_id": target, "message_id": _message_id(last)}
    except Exception as e:
        return {"error": f"BlueChatBox send failed: {e}"}
    finally:
        await client.aclose()


def register(ctx) -> None:
    from . import cli as _cli

    ctx.register_platform(
        name=PLATFORM,
        label="BlueChatBox",
        adapter_factory=lambda cfg: BlueChatBoxAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=[],
        install_hint="hermes bluechatbox connect",
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="BLUECHATBOX_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="BLUECHATBOX_ALLOWED_USERS",
        allow_all_env="BLUECHATBOX_ALLOW_ALL_USERS",
        max_message_length=MAX_MESSAGE_LENGTH,
        emoji="💬",
        platform_hint=(
            "You are chatting with your owner in BlueChatBox, a messenger app, as their AI contact. "
            "Write like a text message: short and friendly. Formatting: *bold*, _italic_, ~strike~, `code`; "
            "for a list, start each line with \"• \". Up to 4,000 characters per message. "
            "You can send photos and files."
        ),
    )
    ctx.register_cli_command(
        name="bluechatbox",
        help="Connect Hermes to BlueChatBox (chat with your agent from your phone)",
        setup_fn=_cli.register_cli,
        handler_fn=_cli.dispatch,
    )
