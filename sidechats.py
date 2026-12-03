"""Side chats: small helpers (chat ids and titles).

A side chat is another 1-1 chat between the agent and its owner. Hermes keeps a session per chat,
so each one is its own conversation. Titles come from the user's own model through ctx.llm (see
adapter.py), or from the message's opening words.
"""

from __future__ import annotations

import re
from typing import Any, Optional

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def is_chat_id(value: Any) -> bool:
    return bool(_UUID.match(str(value or "")))


def _cut(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def title_prompt(text: str, quote: str = "") -> str:
    ctx = f'It continues from: "{_cut(quote, 300)}"\n\n' if quote else ""
    return (
        "Write a short title (2 to 6 words) for a chat that starts with the message below. Reply with the "
        "title only: no quotes, no trailing punctuation, in the message's language.\n\n"
        f'{ctx}Message: "{_cut(text, 600)}"'
    )


def task_title_prompt(text: str) -> str:
    return (
        "Name the task this message asks for in 2 to 6 words, starting with a verb (for example \"Compare travel "
        "strollers\"). Reply with the name only: no quotes, no trailing punctuation, in the message's language.\n\n"
        f'Message: "{_cut(text, 600)}"'
    )


def clean_title(raw: str) -> Optional[str]:
    t = (raw or "").strip().split("\n")[0]
    t = re.sub(r"^(title\s*:\s*)", "", t, flags=re.I).strip().strip("\"'“”*#").rstrip(". ").strip()
    return _cut(t, 60) or None


def opening_words(text: str) -> Optional[str]:
    t = re.sub(r"!?\[[^\]]*\]\([^)]*\)", " ", text or "")
    t = re.sub(r"[*_~`#>]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^(hey|hi|hello|ok|okay|so|please|quick one|can you|could you|would you|help me)\b[\s,!:]*", "", t, flags=re.I)
    t = t.rstrip("?.! ")
    if not t:
        return None
    if len(t) > 40:
        t = t[:40]
        if " " in t[20:]:
            t = t[: t.rfind(" ")]
        t = t.rstrip(",;: ") + "…"
    return t[:1].upper() + t[1:]
