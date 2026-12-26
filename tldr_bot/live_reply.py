"""A reply that's there at once, says what the bot is doing, and then turns into the answer.

It works by editing one message. Signal's apps only allow about 10 edits of a message, so updates
get further and further apart, and the last edits are kept for the answer.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

log = logging.getLogger(__name__)

# Sends the reply, or edits the version with the given timestamp. Returns the new version's timestamp.
Send = Callable[[str, int | None], Awaitable[int | None]]

# Signal's own apps stop at 10, see MESSAGE_MAX_EDIT_COUNT in Signal Desktop. One is for the end.
MAX_STATUS_EDITS = 8
# Seconds before the first update, and how much longer each next one waits. Eight take about 40 minutes.
FIRST_GAP = 2.0
GAP_GROWTH = 2.6
# Once a message has no edits left, the status goes on in a new one, as if this many edits had been made
# already. So a very long answer gets a new message about every 45 minutes.
EDITS_SKIPPED = 4
# An answer that took longer comes as a message of its own, because an edit may not notify anyone.
MAX_EDITED_ANSWER_SECONDS = 30.0
# Signal sends longer texts as an attachment, which not every app takes in an edit. In UTF-8 bytes.
MAX_EDITED_ANSWER_BYTES = 1800
# Seconds after which a status says how to stop the bot.
STOP_HINT_AFTER = 45.0
STOP_HINT = "\n(React with ❌ to stop me)"


class LiveReply:
    def __init__(self, send: Send):
        self._send = send
        self._started_at: float | None = None
        self._timestamp: int | None = None  # of the newest version, which the next edit has to name
        self._shown = ""
        self._wanted = ""
        self._edits = 0
        self._ended = asyncio.Event()
        self._updates: asyncio.Task[None] | None = None
        # Hears the timestamp of every version.
        self.on_sent: Callable[[int], object] = lambda timestamp: None

    async def start(self, status: str) -> None:
        """Post the first status. Does nothing the second time."""
        if self._started_at is not None:
            return
        self._started_at = asyncio.get_running_loop().time()
        self._shown = self._wanted = status
        await self._post(status)

    def show(self, status: str) -> None:
        """Show a new status soon. Ones that come too fast are skipped, only the newest counts."""
        self._wanted = status
        if self._timestamp is not None and not self._ended.is_set() and (self._updates is None or self._updates.done()):
            self._updates = asyncio.create_task(self._update())

    async def _update(self) -> None:
        while self._wanted != self._shown:
            try:
                async with asyncio.timeout(FIRST_GAP * GAP_GROWTH ** min(self._edits, MAX_STATUS_EDITS - 1)):
                    await self._ended.wait()
                return
            except TimeoutError:
                pass
            self._shown = self._wanted
            if self._edits < MAX_STATUS_EDITS:
                self._edits += 1
            else:
                self._timestamp = None
                self._edits = EDITS_SKIPPED
            hint = STOP_HINT if self._took() >= STOP_HINT_AFTER else ""
            await self._post(self._shown + hint)

    def _took(self) -> float:
        return asyncio.get_running_loop().time() - self._started_at if self._started_at is not None else 0.0

    async def _post(self, text: str) -> bool:
        """Send or edit. A failure only costs a status, so it never raises for Signal's errors."""
        try:
            timestamp = await self._send(text, self._timestamp)
        except httpx.HTTPError as e:
            log.warning("Updating a status message failed: %s", e)
            return False
        if timestamp is not None:
            self._timestamp = timestamp
            self.on_sent(timestamp)
        return timestamp is not None

    async def finish(self, text: str, send_new: Callable[[], Awaitable[object]], *, as_new: bool = False, quiet: bool = False) -> None:
        """Turn the status into the final text, or send that with send_new and mark the status as done.

        as_new is for what an edit can't do: add pictures, or notify the people it mentions.
        quiet is for a text that nobody has to be notified of, however long it took.
        """
        self._ended.set()
        if self._updates is not None:
            await self._updates  # an edit that's on its way has to arrive first
        if (
            self._timestamp is not None
            and not as_new
            and (quiet or self._took() <= MAX_EDITED_ANSWER_SECONDS)
            and len(text.encode()) <= MAX_EDITED_ANSWER_BYTES
            and await self._post(text)
        ):
            return
        await send_new()
        if self._timestamp is not None:
            await self._post("✅ Done, see below")
