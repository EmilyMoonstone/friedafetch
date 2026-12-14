"""Drafts: a mail is composed like one to send, but stored in the drafts folder with \\Draft and never sent."""

from __future__ import annotations

from email import message_from_bytes, policy
from email.message import EmailMessage
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import llm
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.friedafetch.const import (
    CONF_ALLOW_SEND_MAIL,
    CONF_APP_PASSWORD,
    CONF_APPLE_ID,
    CONF_PROTECTED_MAILBOXES,
    CONF_READ_ONLY,
    DOMAIN,
    LLM_API_ID,
)
from custom_components.friedafetch.mail import ICloudMail, MailError

from .conftest import APP_PASSWORD, APPLE_ID

MAIL = "custom_components.friedafetch.mail.ICloudMail"


def _mail() -> ICloudMail:
    return ICloudMail(
        "u", "p", from_address="me@example.com", imap_host="h", imap_port=993, smtp_host="s", smtp_port=465
    )


def _original() -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = "Anna <anna@example.org>"
    msg["Subject"] = "Termin"
    msg["Message-ID"] = "<orig@example.org>"
    msg.set_content("Passt dir Dienstag?")
    return msg


async def test_draft_goes_to_the_drafts_folder_and_is_not_sent() -> None:
    mail = _mail()
    with (
        patch.object(mail, "async_special_mailbox", AsyncMock(return_value="Drafts")),
        patch.object(mail, "async_append", AsyncMock(return_value=42)) as append,
        patch.object(mail, "_deliver", AsyncMock()) as deliver,
    ):
        result = await mail.async_save_draft(
            to=["bob@example.com"], subject="Angebot", body="Hallo Bob", bcc=["boss@example.com"]
        )
    deliver.assert_not_awaited()
    box, raw = append.await_args.args
    assert box == "Drafts" and append.await_args.kwargs["flags"] == "\\Draft \\Seen"
    msg = message_from_bytes(raw, policy=policy.default)
    assert msg["To"] == "bob@example.com" and msg["Subject"] == "Angebot"
    assert msg["Bcc"] == "boss@example.com"  # a draft keeps Bcc so the mail program shows it
    assert "Hallo Bob" in msg.get_body(("plain",)).get_content()  # type: ignore[union-attr]
    assert result["uid"] == 42 and result["mailbox"] == "Drafts" and result["sent"] is False


async def test_reply_draft_threads_and_quotes_the_original() -> None:
    mail = _mail()
    with (
        patch.object(mail, "async_special_mailbox", AsyncMock(return_value="Entwürfe")),
        patch.object(mail, "async_fetch_raw", AsyncMock(return_value=(None, _original()))),
        patch.object(mail, "async_append", AsyncMock(return_value=None)) as append,
    ):
        result = await mail.async_save_draft(subject="", body="Ja, passt.", reply_to_uid=7)
    msg = message_from_bytes(append.await_args.args[1], policy=policy.default)
    assert msg["Subject"] == "Re: Termin" and msg["In-Reply-To"] == "<orig@example.org>"
    assert msg["To"] is None  # recipients are optional for a draft
    text = msg.get_body(("plain",)).get_content()  # type: ignore[union-attr]
    assert "Ja, passt." in text and "> Passt dir Dienstag?" in text
    assert result["uid"] is None and result["mailbox"] == "Entwürfe"


async def test_no_drafts_folder_is_an_error() -> None:
    mail = _mail()
    with patch.object(mail, "async_special_mailbox", AsyncMock(return_value=None)):
        with pytest.raises(MailError, match="drafts folder"):
            await mail.async_save_draft(subject="x", body="y")


async def test_append_reports_the_new_uid() -> None:
    mail = _mail()
    client = AsyncMock()
    client.append.return_value = AsyncMock(result="OK", lines=[b"[APPENDUID 1700000000 314] APPEND completed"])

    async def run(op):
        return await op(client)

    with patch.object(mail, "_run", run):
        assert await mail.async_append("Drafts", b"raw", flags="\\Draft") == 314
        client.append.return_value = AsyncMock(result="OK", lines=[b"APPEND completed"])
        assert await mail.async_append("Drafts", b"raw") is None


def _ctx() -> llm.LLMContext:
    return llm.LLMContext(platform="claude", context=Context(), language="de", assistant=None, device_id=None)


async def _api(hass: HomeAssistant, **options):
    entry = MockConfigEntry(
        minor_version=2,
        domain=DOMAIN,
        unique_id=APPLE_ID,
        data={CONF_APPLE_ID: APPLE_ID, CONF_APP_PASSWORD: APP_PASSWORD},
        options=options,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return await llm.async_get_api(hass, LLM_API_ID, _ctx())


async def test_tool_works_while_sending_is_disabled(hass: HomeAssistant, mock_discover: AsyncMock) -> None:
    api = await _api(hass, **{CONF_ALLOW_SEND_MAIL: False})
    names = {tool.name for tool in api.tools}
    assert "mail_create_draft" in names and "mail_send" not in names
    with (
        patch(f"{MAIL}.async_special_mailbox", AsyncMock(return_value="Drafts")),
        patch(f"{MAIL}.async_save_draft", AsyncMock(return_value={"uid": 1, "sent": False})) as save,
        patch(f"{MAIL}.async_send", AsyncMock()) as send,
    ):
        result = await api.async_call_tool(
            llm.ToolInput(tool_name="mail_create_draft", tool_args={"subject": "Hi", "body": "Text"})
        )
    assert result.error is False
    assert save.await_args.kwargs["mailbox"] == "Drafts"
    send.assert_not_awaited()


async def test_tool_needs_a_subject_for_a_new_mail(hass: HomeAssistant, mock_discover: AsyncMock) -> None:
    api = await _api(hass)
    with patch(f"{MAIL}.async_save_draft", AsyncMock()) as save:
        result = await api.async_call_tool(llm.ToolInput(tool_name="mail_create_draft", tool_args={"body": "Text"}))
    assert result.error is True
    save.assert_not_awaited()


async def test_protected_drafts_folder_is_respected(hass: HomeAssistant, mock_discover: AsyncMock) -> None:
    api = await _api(hass, **{CONF_PROTECTED_MAILBOXES: ["Drafts"]})
    with (
        patch(f"{MAIL}.async_special_mailbox", AsyncMock(return_value="Drafts")),
        patch(f"{MAIL}.async_save_draft", AsyncMock()) as save,
    ):
        result = await api.async_call_tool(
            llm.ToolInput(tool_name="mail_create_draft", tool_args={"subject": "Hi", "body": "Text"})
        )
    assert result.error is True and result.data["code"] == "blocked"
    save.assert_not_awaited()


async def test_read_only_hides_the_tool(hass: HomeAssistant, mock_discover: AsyncMock) -> None:
    api = await _api(hass, **{CONF_READ_ONLY: True})
    assert "mail_create_draft" not in {tool.name for tool in api.tools}
