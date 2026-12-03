"""Side chats: helpers for titles and for the Hermes cron jobs that deliver to BlueChatBox.

A side chat is another 1-1 chat between the agent and its owner. Hermes keeps a session per
chat, so each one is its own conversation. These helpers run in a worker thread (they touch the
cron store and may ask the title model), never on the gateway's event loop.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

PLATFORM = "bluechatbox"
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def is_chat_id(value: Any) -> bool:
    return bool(_UUID.match(str(value or "")))


def _cut(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# Titles
# ---------------------------------------------------------------------------


def make_title(text: str, extra: str = "") -> Optional[str]:
    """A short title for a new side chat from the owner's first message: Hermes's own title model
    when it's set up, else its no-model title, else the opening words."""
    src = (text or "").strip() or (extra or "").strip()
    if not src:
        return None
    if text and extra:  # "Continue in new chat": the quoted message says what the chat is about
        src = f"{text.strip()}\n\n(Continuing from: {_cut(extra, 300)})"
    title: Optional[str] = None
    try:
        from agent.title_generator import generate_title

        title = generate_title(src, timeout=20)
    except Exception as e:
        logger.debug("title model unavailable: %s", e)
    if not title:
        try:
            from agent.title_generator import derive_title

            title = derive_title(src)
        except Exception:
            title = None
    if not title:
        words = re.sub(r"\s+", " ", src).strip()
        title = words if len(words) <= 40 else words[:40].rsplit(" ", 1)[0] + "…"
    title = str(title).strip().strip("\"'“”").strip()
    return _cut(title, 60) or None


# ---------------------------------------------------------------------------
# Scheduled jobs
# ---------------------------------------------------------------------------


def _is_bcb_token(token: str, origin: Dict[str, Any]) -> bool:
    low = token.strip().lower()
    if low == PLATFORM or low.startswith(PLATFORM + ":"):
        return True
    return low == "origin" and str((origin or {}).get("platform") or "").lower() == PLATFORM


def delivery_chats(job: Dict[str, Any], main_chat: str) -> List[str]:
    """The BlueChatBox chats a job's output goes to, using cron's own resolver when it can."""
    try:
        from cron.scheduler_delivery import _resolve_delivery_targets

        return [
            str(t.get("chat_id") or main_chat)
            for t in _resolve_delivery_targets(job)
            if str(t.get("platform") or "").lower() == PLATFORM
        ]
    except Exception as e:
        logger.debug("cron resolver unavailable (%s); reading deliver directly", e)
    out: List[str] = []
    origin = job.get("origin") or {}
    for tok in str(job.get("deliver") or "").split(","):
        tok = tok.strip()
        low = tok.lower()
        if low == PLATFORM:
            out.append(main_chat)
        elif low.startswith(PLATFORM + ":"):
            out.append(tok.split(":", 1)[1].split(":", 1)[0] or main_chat)
        elif low == "origin" and str(origin.get("platform") or "").lower() == PLATFORM:
            out.append(str(origin.get("chat_id") or main_chat))
    return out


def collect_jobs(main_chat: str) -> Optional[List[Dict[str, Any]]]:
    """Every cron job that delivers to BlueChatBox, in the shape report_scheduled_jobs takes.
    None when this Hermes has no cron store to read."""
    try:
        from cron.jobs import list_jobs
    except Exception:
        return None
    jobs: List[Dict[str, Any]] = []
    for j in list_jobs(include_disabled=True):
        state = str(j.get("state") or "")
        if state == "completed":
            continue
        chats = delivery_chats(j, main_chat)
        if not chats:
            continue
        chat = chats[0]
        paused = state == "paused" or not j.get("enabled", True)
        item: Dict[str, Any] = {
            "job_id": str(j.get("id")),
            "title": _cut(j.get("name") or j.get("prompt") or "Scheduled job", 200),
            "schedule": _cut(j.get("schedule_display") or "", 200) or "Scheduled",
            "paused": paused,
        }
        if j.get("next_run_at") and not paused:
            item["next_run_at"] = str(j["next_run_at"])
        if chat and chat != main_chat and is_chat_id(chat):
            item["chat_id"] = chat
        jobs.append(item)
    return jobs[:200]


def jobs_in_chat(chat_id: str, main_chat: str) -> List[str]:
    try:
        from cron.jobs import list_jobs
    except Exception:
        return []
    return [
        str(j.get("id")) for j in list_jobs(include_disabled=True)
        if chat_id in delivery_chats(j, main_chat) and j.get("enabled", True)
    ]


def moved_deliver(job: Dict[str, Any], new_chat: str) -> str:
    """The job's deliver setting with its BlueChatBox target pointed at another chat."""
    origin = job.get("origin") or {}
    out: List[str] = []
    placed = False
    for tok in str(job.get("deliver") or "").split(","):
        t = tok.strip()
        if not t:
            continue
        if _is_bcb_token(t, origin):
            if not placed:
                out.append(f"{PLATFORM}:{new_chat}")
                placed = True
            continue
        out.append(t)
    if not placed:
        out.append(f"{PLATFORM}:{new_chat}")
    return ",".join(out)


def pause_jobs_in_chat(chat_id: str, main_chat: str, title: str = "") -> int:
    """The chat was deleted: pause the jobs that post into it (the owner can resume them elsewhere)."""
    try:
        from cron.jobs import pause_job
    except Exception:
        return 0
    n = 0
    reason = f"Its BlueChatBox chat{f' {title!r}' if title else ''} was deleted"
    for job_id in jobs_in_chat(chat_id, main_chat):
        try:
            if pause_job(job_id, reason=reason):
                n += 1
        except Exception as e:
            logger.warning("Could not pause cron job %s: %s", job_id, e)
    return n


def apply_job_event(kind: str, job_id: str, move_to: Optional[str] = None) -> bool:
    """The owner tapped Pause, Resume (maybe \"Resume here\" in another chat) or Delete in the app."""
    if not job_id:
        return False
    try:
        from cron import jobs as cj
    except Exception:
        return False
    if kind == "job.pause":
        return bool(cj.pause_job(job_id, reason="Paused from BlueChatBox"))
    if kind == "job.delete":
        return bool(cj.remove_job(job_id))
    if kind == "job.resume":
        if move_to and is_chat_id(move_to):
            job = cj.get_job(job_id)
            if job:
                cj.update_job(job_id, {"deliver": moved_deliver(job, str(move_to))})
        return bool(cj.resume_job(job_id))
    return False
