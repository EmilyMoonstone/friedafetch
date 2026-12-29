"""New mail in the inbox as a Home Assistant event, for automations (e.g. a push when a certain sender writes).

Looks every ten minutes on the account's own IMAP connection. Nothing in the mailbox changes: STATUS, SEARCH and
``BODY.PEEK`` of the headers. The highest UID seen is kept with the account's state, so mail that came while Home
Assistant was down is reported afterwards, and none twice.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started

from .const import NEW_MAIL_EVENT
from .mail import ICloudMail, MailError
from .util import sanitize_text

_LOGGER = logging.getLogger(__name__)

INBOX = "INBOX"
INTERVAL = timedelta(minutes=10)
FIRST_LOOK = 15  # seconds after the start: automations attach their triggers at the same moment
BATCH = 100  # headers per FETCH
_MAX_TEXT = 500


class NewMailWatcher:
    """Fires one event per new message in the inbox of an account."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        mail: ICloudMail,
        account: str,
        stored: Any,
        on_change: Callable[[], None],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._mail = mail
        self._account = account
        self._on_change = on_change
        self._uidvalidity: int | None = None
        self._last_uid: int | None = None  # None: never looked, the first look only notes where the inbox stands
        self._failing = False
        self._running = False
        self._timers: list[CALLBACK_TYPE] = []
        if isinstance(stored, dict) and isinstance(stored.get("last_uid"), int):
            self._last_uid = stored["last_uid"]
            validity = stored.get("uidvalidity")
            self._uidvalidity = validity if isinstance(validity, int) else None

    def export(self) -> dict[str, Any]:
        return {"uidvalidity": self._uidvalidity, "last_uid": self._last_uid}

    @callback
    def async_start(self) -> None:
        """Look regularly from the moment Home Assistant has started until the entry is unloaded."""

        @callback
        def started(_hass: HomeAssistant) -> None:
            self._timers.append(async_call_later(self._hass, FIRST_LOOK, self._look))
            self._timers.append(async_track_time_interval(self._hass, self._look, INTERVAL, cancel_on_shutdown=True))

        self._entry.async_on_unload(self._stop)
        self._entry.async_on_unload(async_at_started(self._hass, started))

    @callback
    def _stop(self) -> None:
        while self._timers:
            self._timers.pop()()

    @callback
    def _look(self, _now: datetime) -> None:
        if not self._running:  # a slow server: the look before is still busy
            # a task of the entry: an unload cancels it
            self._entry.async_create_background_task(self._hass, self.async_look(), "friedafetch new mail")

    async def async_look(self) -> None:
        """One look; a failure is logged once until a look works again."""
        self._running = True
        try:
            await self._check()
        except Exception as err:  # noqa: BLE001 - whatever it is, the next look tries again
            if not self._failing:
                _LOGGER.warning("Looking for new mail of %s failed, trying again: %s", self._account, err or repr(err))
            self._failing = True
        else:
            if self._failing:
                _LOGGER.info("Looking for new mail of %s works again", self._account)
            self._failing = False
        finally:
            self._running = False

    async def _check(self) -> None:
        status = await self._mail.async_status(INBOX)
        uidnext, validity = status.get("uidnext"), status.get("uidvalidity")
        if uidnext is None:
            raise MailError("the server does not name the next UID of the inbox")
        if self._last_uid is None or validity != self._uidvalidity:
            # first look, or the server renumbered the mailbox: what is new cannot be told, start from here
            self._uidvalidity = validity
            self._advance(uidnext - 1)
            return
        if uidnext <= self._last_uid + 1:
            return
        uids = await self._mail.async_new_uids(INBOX, self._last_uid)
        for start in range(0, len(uids), BATCH):
            batch = uids[start : start + BATCH]
            summaries = await self._mail.async_summaries(INBOX, batch)
            # no await from here on: events and the noted UID go together
            for summary in summaries:
                self._fire(summary)
            self._advance(batch[-1])

    @callback
    def _advance(self, uid: int) -> None:
        self._last_uid = uid
        self._on_change()

    @callback
    def _fire(self, summary: dict[str, Any]) -> None:
        sender = (summary["from"] or [{}])[0]
        self._hass.bus.async_fire(
            NEW_MAIL_EVENT,
            {
                "account": self._account,
                "from_name": sanitize_text(sender.get("name"), _MAX_TEXT),
                "from_address": sanitize_text(sender.get("email"), _MAX_TEXT),
                "subject": (summary["subject"] or "")[:_MAX_TEXT],
                "date": summary["date"],
                "uid": summary["uid"],
                "folder": INBOX,
            },
        )
