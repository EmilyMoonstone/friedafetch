"""New mail in the inbox as an event: what is new, what survives a restart, and what a failure does."""

from __future__ import annotations

import logging
from collections.abc import Generator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import CoreState, Event, HomeAssistant
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.friedafetch.const import CONF_ENABLE_MAIL, NEW_MAIL_EVENT
from custom_components.friedafetch.mail import ICloudMail, MailError

from .conftest import APPLE_ID
from .test_state import _setup


def _header(sender: str, subject: str) -> bytes:
    return f"From: {sender}\r\nSubject: {subject}\r\nDate: Tue, 29 Dec 2026 10:00:00 +0100\r\n\r\n".encode()


class Inbox:
    """The server side of one inbox, on the level of the IMAP commands."""

    def __init__(self) -> None:
        self.mails: dict[int, bytes] = {}
        self.uidnext = 1
        self.uidvalidity = 7
        self.error: Exception | None = None
        self.commands: list[str] = []
        self.protocol = SimpleNamespace(capabilities=set())

    def add(self, sender: str = "Anna <anna@example.com>", subject: str = "Hi") -> None:
        self.mails[self.uidnext] = _header(sender, subject)
        self.uidnext += 1

    def _answer(self, *lines: bytes) -> SimpleNamespace:
        if self.error:
            raise self.error
        return SimpleNamespace(result="OK", lines=list(lines))

    async def select(self, mailbox: str) -> SimpleNamespace:
        self.commands.append(f"SELECT {mailbox}")
        return self._answer(
            f"{len(self.mails)} EXISTS".encode(),
            f"OK [UIDVALIDITY {self.uidvalidity}] ok".encode(),
            f"OK [UIDNEXT {self.uidnext}] ok".encode(),
        )

    async def status(self, mailbox: str, _items: str) -> SimpleNamespace:
        self.commands.append(f"STATUS {mailbox}")
        return self._answer(f'"INBOX" (UIDNEXT {self.uidnext} UIDVALIDITY {self.uidvalidity})'.encode())

    async def uid_search(self, *criteria: str, charset: str | None) -> SimpleNamespace:
        self.commands.append("SEARCH " + " ".join(criteria))
        if criteria[0] == "UNSEEN":
            return self._answer(b"")
        low = int(criteria[1].split(":")[0])
        found = [u for u in self.mails if u >= low] or list(self.mails)[-1:]  # "n:*" names the last one at least
        return self._answer(" ".join(map(str, found)).encode())

    async def uid(self, command: str, uids: str, parts: str) -> SimpleNamespace:
        self.commands.append(f"{command.upper()} {parts}")
        lines: list[bytes] = []
        for seq, uid in enumerate(map(int, uids.split(",")), 1):
            if uid in self.mails:
                data = self.mails[uid]
                head = f"{seq} FETCH (UID {uid} FLAGS () RFC822.SIZE 9 BODY[HEADER.FIELDS (FROM)] {{{len(data)}}}"
                lines += [head.encode(), data, b")"]
        return self._answer(*lines)


@pytest.fixture(autouse=True)
def look_for_new_mail() -> None:
    """Here the looks are what is tested (conftest switches them off)."""


@pytest.fixture
def inbox(mock_discover: AsyncMock) -> Generator[Inbox]:
    server = Inbox()

    async def ensure(_self: ICloudMail) -> Inbox:
        return server

    with patch.object(ICloudMail, "_ensure", ensure), patch.object(ICloudMail, "_drop", AsyncMock()):
        yield server


async def _later(hass: HomeAssistant, freezer: Any, minutes: float = 10.1) -> None:
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _subjects(events: list[Event]) -> list[str]:
    return [e.data["subject"] for e in events]


async def test_event_for_new_mail_only(hass: HomeAssistant, inbox: Inbox, freezer: Any) -> None:
    events = async_capture_events(hass, NEW_MAIL_EVENT)
    inbox.add(subject="old")
    await _setup(hass)
    await _later(hass, freezer)
    assert inbox.commands and events == []  # the first look only notes where the inbox stands

    inbox.add("=?utf-8?q?J=C3=B6rg_M=C3=BCller?= <joerg@example.com>", "=?utf-8?b?R3LDvMOfZQ==?=")
    inbox.add("plain@example.com", "second")
    await _later(hass, freezer)
    assert events[0].data == {
        "account": APPLE_ID,
        "from_name": "Jörg Müller",
        "from_address": "joerg@example.com",
        "subject": "Grüße",
        "date": "2026-12-29T10:00+01:00",
        "uid": 2,
        "folder": "INBOX",
    }
    assert _subjects(events) == ["Grüße", "second"]
    assert events[1].data["from_name"] == ""

    await _later(hass, freezer)
    assert len(events) == 2  # none twice

    # only reading: the headers with PEEK, no STORE
    fetches = [c for c in inbox.commands if c.startswith("FETCH")]
    assert fetches and all("BODY.PEEK[HEADER.FIELDS" in c for c in fetches)
    assert {c.split()[0] for c in inbox.commands} <= {"SELECT", "STATUS", "SEARCH", "FETCH"}


async def test_first_mail_of_an_empty_inbox_and_many_at_once(hass: HomeAssistant, inbox: Inbox, freezer: Any) -> None:
    events = async_capture_events(hass, NEW_MAIL_EVENT)
    await _setup(hass)
    await _later(hass, freezer)
    for i in range(230):
        inbox.add(subject=f"m{i}")
    del inbox.mails[5]  # deleted again on another device
    await _later(hass, freezer)
    assert [e.data["uid"] for e in events] == [u for u in range(1, 231) if u != 5]


async def test_mail_during_a_reload_is_reported_once(hass: HomeAssistant, inbox: Inbox, freezer: Any) -> None:
    events = async_capture_events(hass, NEW_MAIL_EVENT)
    entry = await _setup(hass)
    await _later(hass, freezer)
    inbox.add(subject="before")
    await _later(hass, freezer)
    assert await hass.config_entries.async_unload(entry.entry_id)
    inbox.add(subject="meanwhile")
    commands = len(inbox.commands)
    await _later(hass, freezer, 25)
    assert len(inbox.commands) == commands  # the timers are gone

    assert await hass.config_entries.async_setup(entry.entry_id)
    await _later(hass, freezer)
    assert _subjects(events) == ["before", "meanwhile"]


async def test_state_is_stored(hass: HomeAssistant, inbox: Inbox, freezer: Any, hass_storage: dict[str, Any]) -> None:
    inbox.add()
    entry = await _setup(hass)
    await _later(hass, freezer)
    await _later(hass, freezer, 0.1)
    assert hass_storage[f"friedafetch.state.{entry.entry_id}"]["data"]["new_mail"] == {
        "uidvalidity": 7,
        "last_uid": 1,
    }


async def test_renumbered_mailbox_starts_afresh(hass: HomeAssistant, inbox: Inbox, freezer: Any) -> None:
    events = async_capture_events(hass, NEW_MAIL_EVENT)
    await _setup(hass)
    await _later(hass, freezer)
    inbox.uidvalidity = 8
    inbox.add(subject="renumbered")
    await _later(hass, freezer)
    assert events == []
    inbox.add(subject="new")
    await _later(hass, freezer)
    assert _subjects(events) == ["new"]


async def test_failure_is_logged_once_and_nothing_is_lost(
    hass: HomeAssistant, inbox: Inbox, freezer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    events = async_capture_events(hass, NEW_MAIL_EVENT)
    await _setup(hass)
    await _later(hass, freezer)
    inbox.add(subject="waiting")
    inbox.error = MailError("server gone")

    def warnings() -> int:
        return sum(
            r.levelno >= logging.WARNING and "new mail" in r.getMessage() and APPLE_ID in r.getMessage()
            for r in caplog.records
        )

    await _later(hass, freezer)
    await _later(hass, freezer)
    assert events == [] and warnings() == 1
    inbox.error = None
    await _later(hass, freezer)
    assert _subjects(events) == ["waiting"]
    inbox.error = MailError("gone again")
    await _later(hass, freezer)
    assert warnings() == 2


async def test_waits_for_the_start_of_home_assistant(hass: HomeAssistant, inbox: Inbox, freezer: Any) -> None:
    hass.set_state(CoreState.starting)
    await _setup(hass)
    await _later(hass, freezer)
    assert inbox.commands == []


async def test_no_look_without_mail(hass: HomeAssistant, inbox: Inbox, freezer: Any) -> None:
    entry: MockConfigEntry = await _setup(hass, **{CONF_ENABLE_MAIL: False})
    await _later(hass, freezer)
    assert inbox.commands == []
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_looks_every_ten_minutes(hass: HomeAssistant, inbox: Inbox, freezer: Any) -> None:
    await _setup(hass)
    await _later(hass, freezer, 0.5)  # the first look, shortly after the start
    commands = len(inbox.commands)
    assert commands
    await _later(hass, freezer, 9)
    assert len(inbox.commands) == commands
    await _later(hass, freezer, 1)
    assert len(inbox.commands) > commands
