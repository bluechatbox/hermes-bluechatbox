"""Limits on the files of one message."""
from __future__ import annotations

import asyncio
import time


# One message's files together: how many, how much, and how long, so no message can keep a chat waiting or fill the disk.
MAX_MESSAGE_FILES = 20
MAX_MESSAGE_BYTES = 100 * 1024 * 1024
MAX_MESSAGE_SECONDS = 120


class MessageFiles:
    """Downloads one message's files within the limits above. ``download(a, cap)`` gets one file of at most ``cap``
    bytes and returns (file, size, problem, too_large); ``each`` is how big one file may be."""

    def __init__(self, download, each, files=MAX_MESSAGE_FILES, total=MAX_MESSAGE_BYTES, seconds=MAX_MESSAGE_SECONDS):
        self._download, self._each, self._files, self._left = download, each, files, total
        self._end = time.monotonic() + seconds
        self._count = self.skipped = 0

    async def next(self, a):
        """(file, problem); (None, "") when this message has used up what one message may."""
        self._count += 1
        wait = self._end - time.monotonic()
        if self._count > self._files or self._left <= 0 or wait <= 0:
            self.skipped += 1
            return None, ""
        cap = min(self._each, self._left)
        try:
            got, size, problem, too_large = await asyncio.wait_for(self._download(a, cap), wait)
        except asyncio.TimeoutError:
            self.skipped += 1
            return None, ""
        if got is None and too_large and cap < self._each:
            # Too big for what's left of this message, though not for a file on its own.
            self.skipped += 1
            self._left = 0
            return None, ""
        self._left -= size
        return got, problem

    def note(self):
        """What to tell the person about the files that were left out."""
        n = self.skipped
        if not n:
            return ""
        return f"{n} more file{'s' if n > 1 else ''}: that's too much for one message, so please send {'them' if n > 1 else 'it'} separately"
