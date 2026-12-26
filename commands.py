"""The agent's commands (/new, /status, its skills…), reported to BlueChatBox so the owner's apps can list them when
they type "/". Only once BlueChatBox says it takes them (whoami: features.command_list). In an encrypted chat the list
goes encrypted (e2e.py), as job titles do."""

import json
import re
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set, Tuple

NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MOST = 150
# Words can follow these, but they hardly ever do: a tap sends them at once.
AT_ONCE = {"new", "status", "stop", "compact", "compress", "help", "usage", "whoami"}
ASK_AGAIN = 3600     # seconds between looks for the feature while it's off
RETRY = 600          # ...and after a report that failed

Row = Tuple[str, str, bool, str]  # name, description, whether words can follow it, "command" or "skill"


def _line(t: Any, n: int) -> str:
    s = re.sub(r"\s+", " ", str(t or "")).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def arrange(rows: Iterable[Row], first: List[str], hidden: Set[str]) -> List[Dict[str, Any]]:
    """Everyday commands first, the rest in the agent's own order, then skills by name; no name twice."""
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for name, description, takes_text, group in rows:
        name = str(name or "").lstrip("/").lower()
        if not NAME.match(name) or name in seen or name in hidden:
            continue
        seen.add(name)
        out.append({"name": name, "description": _line(description, 120), "takes_text": bool(takes_text) and (group == "skill" or name not in AT_ONCE),
                    "group": "skill" if group == "skill" else "command"})
    commands = [c for c in out if c["group"] == "command"]
    commands.sort(key=lambda c: first.index(c["name"]) if c["name"] in first else len(first))
    return (commands + sorted((c for c in out if c["group"] == "skill"), key=lambda c: c["name"]))[:MOST]


class Reporter:
    """Sends the list when BlueChatBox takes it: at the start, when it changes and after ``dirty`` is set."""

    def __init__(self) -> None:
        self.on = False
        self.dirty = True
        self._sig: Optional[str] = None
        self._wait_until = 0.0

    def features(self, who: Any) -> None:
        self.on = bool(((who or {}).get("features") or {}).get("command_list"))
        if not self.on:
            self._wait_until = time.time() + ASK_AGAIN

    async def tick(self, call: Callable[..., Awaitable[Any]], collect: Callable[[], Awaitable[Optional[List[Dict[str, Any]]]]]) -> None:
        if time.time() < self._wait_until:
            return
        if not self.on:
            self.features(await call("whoami"))
            if not self.on:
                return
        commands = await collect()
        if commands is None:
            return
        sig = json.dumps(commands, sort_keys=True)
        if not self.dirty and sig == self._sig:
            return
        if not commands and self._sig is None:
            return
        self.dirty = False
        try:
            await call("report_commands", {"commands": commands}, timeout=20)
            self._sig = sig
        except Exception:
            self.dirty = True
            self._wait_until = time.time() + RETRY
            raise
