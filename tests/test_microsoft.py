"""Microsoft 365: sign-in with a code, renewal of the tokens, and IMAP and SMTP with XOAUTH2."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, patch

import aioimaplib
import aiosmtplib
import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import llm
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.friedafetch import build_clients
from custom_components.friedafetch.const import (
    CONF_APP_PASSWORD,
    CONF_APPLE_ID,
    CONF_APPROVAL_SEND,
    CONF_ENABLE_CALENDAR,
    CONF_ENABLE_CONTACTS,
    CONF_ENABLE_NOTES,
    CONF_MAX_RESULTS,
    DOMAIN,
    LLM_API_ID,
)
from custom_components.friedafetch.diagnostics import async_get_config_entry_diagnostics
from custom_components.friedafetch.mail import ICloudMail, MailAuthError, MailError, xoauth2_string
from custom_components.friedafetch.microsoft import (
    CONF_CLIENT_ID,
    CONF_REFRESH_TOKEN,
    CONF_TENANT,
    MicrosoftAuth,
    MicrosoftError,
    SignInRefused,
    Tokens,
    valid_client_id,
    valid_tenant,
)
from custom_components.friedafetch.providers import CONF_PROVIDER

LOGIN = "anna@verein.example"
TENANT = "verein.example"
CLIENT = "11111111-2222-3333-4444-555555555555"
BASE = f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0"
MAIL = "custom_components.friedafetch.mail.ICloudMail"


def _answer(access: str = "access-1", refresh: str | None = "refresh-2", expires_in: int = 3600) -> dict[str, Any]:
    return {"access_token": access, "expires_in": expires_in} | ({"refresh_token": refresh} if refresh else {})


def _error(error: str, text: str = "") -> dict[str, Any]:
    return {"error": error, "error_description": text}


def _entry(**options: Any) -> MockConfigEntry:
    return MockConfigEntry(
        minor_version=2,
        domain=DOMAIN,
        title=LOGIN,
        unique_id=LOGIN,
        data={
            CONF_PROVIDER: "microsoft",
            CONF_APPLE_ID: LOGIN,
            CONF_TENANT: TENANT,
            CONF_CLIENT_ID: CLIENT,
            CONF_REFRESH_TOKEN: "refresh-1",
        },
        options=options,
    )


@pytest.fixture
def mail_login() -> Any:
    with patch(f"{MAIL}.async_test_login", new_callable=AsyncMock) as mocked:
        yield mocked


@pytest.fixture(autouse=True)
def no_polling_pause() -> Any:
    real = asyncio.sleep
    with patch("custom_components.friedafetch.microsoft.asyncio.sleep", lambda _s: real(0)):
        yield


# ------------------------------------------------------------------ tokens
def test_xoauth2_string() -> None:
    assert base64.b64decode(xoauth2_string("a@b.example", "tok")) == b"user=a@b.example\x01auth=Bearer tok\x01\x01"


def test_tenant_and_client_id() -> None:
    assert valid_tenant("verein.example") and valid_tenant(CLIENT)
    for bad in ("", "a/b", "a..b", "..", "a?b", "a b", "a.example\n", "-a"):
        assert not valid_tenant(bad), bad
    assert valid_client_id(CLIENT) and not valid_client_id("11111111-2222") and not valid_client_id(CLIENT + "\n")


def test_tokens_stay_out_of_repr() -> None:
    assert "geheim" not in repr(Tokens("geheim-a", 1.0, "geheim-r"))


async def test_token_is_kept_until_shortly_before_its_end(hass: HomeAssistant, aioclient_mock: Any) -> None:
    aioclient_mock.post(f"{BASE}/token", json=_answer())
    seen: list[tuple[str, str]] = []
    auth = MicrosoftAuth(
        async_get_clientsession(hass),
        TENANT,
        CLIENT,
        "refresh-1",
        on_new_refresh_token=lambda o, n: seen.append((o, n)),
    )
    # several connections at once: one renewal
    assert set(await asyncio.gather(*(auth.async_access_token() for _ in range(3)))) == {"access-1"}
    assert aioclient_mock.call_count == 1
    form = aioclient_mock.mock_calls[0][2]
    assert form["grant_type"] == "refresh_token" and form["refresh_token"] == "refresh-1"
    assert form["scope"].split() == [
        "https://outlook.office.com/IMAP.AccessAsUser.All",
        "https://outlook.office.com/SMTP.Send",
        "offline_access",
    ]
    assert seen == [("refresh-1", "refresh-2")]

    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{BASE}/token", json=_answer("access-2", None))
    now = time.time()
    with patch("custom_components.friedafetch.microsoft.time.time", return_value=now + 3600 - 310):
        assert await auth.async_access_token() == "access-1"
    with patch("custom_components.friedafetch.microsoft.time.time", return_value=now + 3600 - 290):
        assert await auth.async_access_token() == "access-2"
    assert aioclient_mock.mock_calls[0][2]["refresh_token"] == "refresh-2"
    assert len(seen) == 1  # no new refresh token: the old one stays


async def test_rejected_token_is_renewed_once_for_all(hass: HomeAssistant, aioclient_mock: Any) -> None:
    aioclient_mock.post(f"{BASE}/token", json=_answer("access-2"))
    auth = MicrosoftAuth(
        async_get_clientsession(hass), TENANT, CLIENT, "refresh-1", tokens=Tokens("access-1", time.time() + 3000)
    )
    assert await auth.async_access_token(rejected="access-1") == "access-2"
    assert await auth.async_access_token(rejected="access-1") == "access-2"
    assert aioclient_mock.call_count == 1


async def test_refused_and_unreachable_are_different(hass: HomeAssistant, aioclient_mock: Any) -> None:
    auth = MicrosoftAuth(async_get_clientsession(hass), TENANT, CLIENT, "refresh-1")
    aioclient_mock.post(
        f"{BASE}/token",
        status=400,
        json=_error("invalid_grant", "AADSTS50173: The grant has expired. Trace ID: 1\r\nCorrelation ID: 2"),
    )
    with pytest.raises(SignInRefused) as refused:
        await auth.async_access_token()
    assert refused.value.aadsts == "50173" and str(refused.value) == "AADSTS50173: The grant has expired."
    for kwargs in (
        {"exc": TimeoutError()},
        {"status": 503, "text": "<html>"},
        {"status": 503, "json": _error("temporarily_unavailable")},
        {"json": ["x"]},
        {"json": {}},
    ):
        aioclient_mock.clear_requests()
        aioclient_mock.post(f"{BASE}/token", **kwargs)
        with pytest.raises(MicrosoftError) as err:
            await auth.async_access_token()
        assert not isinstance(err.value, SignInRefused), kwargs


# ------------------------------------------------------------- config flow
async def _to_form(hass: HomeAssistant) -> str:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_PROVIDER: "microsoft"})
    assert result["step_id"] == "microsoft"
    return result["flow_id"]


def _device_code(aioclient_mock: Any) -> None:
    aioclient_mock.post(
        f"{BASE}/devicecode",
        json={
            "user_code": "ABCD1234",
            "device_code": "device-secret",
            "verification_uri": "https://microsoft.com/devicelogin",
            "interval": 5,
            "expires_in": 900,
        },
    )


async def _sign_in(hass: HomeAssistant, flow_id: str, token: AsyncMock, form: dict[str, str]) -> Any:
    """Submit the form, check the code shown, let the user 'sign in' and go on."""
    release = asyncio.Event()

    async def wait(*args: Any) -> Any:
        await release.wait()
        return await token(*args)

    with patch("custom_components.friedafetch.config_flow.async_wait_for_sign_in", wait):
        result = await hass.config_entries.flow.async_configure(flow_id, form)
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        assert result["description_placeholders"] == {"url": "https://microsoft.com/devicelogin", "code": "ABCD1234"}
        release.set()
        await hass.async_block_till_done()
        return await hass.config_entries.flow.async_configure(flow_id)


async def test_flow_signs_in_with_a_code(hass: HomeAssistant, aioclient_mock: Any, mail_login: AsyncMock) -> None:
    flow_id = await _to_form(hass)
    _device_code(aioclient_mock)
    token = AsyncMock(return_value=Tokens("access-1", time.time() + 3600, "refresh-1"))
    with patch("custom_components.friedafetch.async_setup_entry", return_value=True):
        # no tenant given: the domain of the address
        result = await _sign_in(hass, flow_id, token, {CONF_APPLE_ID: LOGIN.upper(), CONF_CLIENT_ID: f" {CLIENT} "})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_PROVIDER: "microsoft",
        CONF_APPLE_ID: LOGIN,
        CONF_TENANT: TENANT,
        CONF_CLIENT_ID: CLIENT,
        CONF_REFRESH_TOKEN: "refresh-1",
        "from_address": LOGIN,
    }
    assert CONF_APP_PASSWORD not in result["data"]
    assert result["options"][CONF_APPROVAL_SEND] is True  # never sends without the user's approval
    for key in (CONF_ENABLE_CALENDAR, CONF_ENABLE_CONTACTS, CONF_ENABLE_NOTES):
        assert result["options"][key] is False
    assert mail_login.await_count == 1


async def test_flow_errors(hass: HomeAssistant, aioclient_mock: Any, mail_login: AsyncMock) -> None:
    flow_id = await _to_form(hass)
    form = {CONF_APPLE_ID: LOGIN, CONF_TENANT: TENANT, CONF_CLIENT_ID: CLIENT}

    async def submit(**changes: str) -> str:
        result = await hass.config_entries.flow.async_configure(flow_id, {**form, **changes})
        assert result["type"] is FlowResultType.FORM
        return result["errors"]["base"]

    assert await submit(**{CONF_TENANT: "evil/../x"}) == "ms_invalid_tenant"
    assert await submit(**{CONF_CLIENT_ID: "geheim"}) == "ms_invalid_client_id"
    assert aioclient_mock.call_count == 0
    aioclient_mock.post(
        f"{BASE}/devicecode", status=400, json=_error("unauthorized_client", "AADSTS700016: Application not found")
    )
    assert await submit() == "ms_app_not_found"

    aioclient_mock.clear_requests()
    _device_code(aioclient_mock)
    for raised, key in (
        (SignInRefused("AADSTS7000218: secret", error="invalid_client", aadsts="7000218"), "ms_public_client"),
        (MicrosoftError("AADSTS53003: blocked", error="access_denied", aadsts="53003"), "ms_blocked"),
        (MicrosoftError("The code has expired", error="expired_token"), "ms_expired"),
        (MicrosoftError("no", error="authorization_declined"), "ms_declined"),
        (MicrosoftError("AADSTS1: other", error="server_error", aadsts="1"), "ms_refused"),
    ):
        result = await _sign_in(hass, flow_id, AsyncMock(side_effect=raised), form)
        assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": key}
    assert result["description_placeholders"]["detail"] == "AADSTS1: other"
    mail_login.assert_not_awaited()

    # signed in with another account, or IMAP is off
    tokens = AsyncMock(return_value=Tokens("access-1", time.time() + 3600, "refresh-1"))
    for failure, key in ((MailAuthError("no"), "ms_mailbox"), (MailError("no"), "cannot_connect")):
        mail_login.side_effect = failure
        result = await _sign_in(hass, flow_id, tokens, form)
        assert result["errors"] == {"base": key}


async def test_polling(hass: HomeAssistant, aioclient_mock: Any) -> None:
    from custom_components.friedafetch.microsoft import (  # noqa: PLC0415
        async_request_device_code,
        async_wait_for_sign_in,
    )

    session = async_get_clientsession(hass)
    _device_code(aioclient_mock)
    code = await async_request_device_code(session, TENANT, CLIENT)
    assert "device-secret" not in repr(code)
    answers = [
        MicrosoftError("", error="authorization_pending"),
        MicrosoftError("", error="slow_down"),
        MicrosoftError("not reachable"),  # a moment offline does not end the sign-in
        _answer(),
    ]
    with patch("custom_components.friedafetch.microsoft._post", AsyncMock(side_effect=answers)) as post:
        tokens = await async_wait_for_sign_in(session, TENANT, CLIENT, code)
    assert tokens.refresh_token == "refresh-2" and post.await_count == 4
    with (
        patch(
            "custom_components.friedafetch.microsoft._post",
            AsyncMock(side_effect=MicrosoftError("", error="authorization_declined")),
        ),
        pytest.raises(MicrosoftError),
    ):
        await async_wait_for_sign_in(session, TENANT, CLIENT, code)


# ---------------------------------------------------------- running account
async def test_new_refresh_token_is_stored_without_a_reload(
    hass: HomeAssistant, aioclient_mock: Any, mail_login: AsyncMock
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    clients = entry.runtime_data
    aioclient_mock.post(f"{BASE}/token", json=_answer())
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await clients.mail._access_token()  # noqa: SLF001
        await hass.async_block_till_done()
        assert entry.data[CONF_REFRESH_TOKEN] == "refresh-2"
        reload.assert_not_called()
        hass.config_entries.async_update_entry(entry, options={CONF_MAX_RESULTS: 5})
        await hass.async_block_till_done()
        reload.assert_called_once()
    text = str(await async_get_config_entry_diagnostics(hass, entry))
    for secret in ("refresh-2", CLIENT, TENANT, LOGIN):
        assert secret not in text


async def test_revoked_sign_in_stops_all_connections_and_asks_again(
    hass: HomeAssistant, aioclient_mock: Any, mail_login: AsyncMock
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    clients = entry.runtime_data
    second = clients.mail_factory()
    aioclient_mock.post(f"{BASE}/token", status=400, json=_error("invalid_grant", "AADSTS50173: expired"))
    with patch("custom_components.friedafetch.mail.aioimaplib.IMAP4_SSL") as imap:
        with pytest.raises(MailAuthError):
            await clients.mail.async_mailboxes()
        with pytest.raises(MailAuthError, match="sign in again"):
            await second.async_mailboxes()
    imap.assert_not_called()
    assert aioclient_mock.call_count == 1
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert [f["step_id"] for f in flows] == ["microsoft_reauth"]

    # sign in again: the account runs with the new token
    aioclient_mock.clear_requests()
    _device_code(aioclient_mock)
    token = AsyncMock(return_value=Tokens("access-9", time.time() + 3600, "refresh-9"))
    result = await _sign_in(hass, flows[0]["flow_id"], token, {CONF_TENANT: TENANT, CONF_CLIENT_ID: CLIENT})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_REFRESH_TOKEN] == "refresh-9" and entry.data[CONF_APPLE_ID] == LOGIN
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not clients and not entry.runtime_data.mail.auth_failed


async def test_offline_sign_in_service_is_no_refusal(hass: HomeAssistant, aioclient_mock: Any) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    aioclient_mock.post(f"{BASE}/token", exc=TimeoutError())
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.config_entries.flow.async_progress()


async def test_tools_and_send_approval(hass: HomeAssistant, mail_login: AsyncMock) -> None:
    entry = _entry(**{CONF_APPROVAL_SEND: True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    api = await llm.async_get_api(
        hass,
        LLM_API_ID,
        llm.LLMContext(platform="test", context=Context(), language="de", assistant=None, device_id=None),
    )
    names = {t.name for t in api.tools}
    assert {
        "mail_search", "mail_get", "mail_move", "mail_mark", "mail_delete", "mail_send", "mail_create_draft",
    } <= names, names  # fmt: skip
    assert not any(n.startswith(("calendar_", "contacts_", "notes_")) for n in names)
    with patch(f"{MAIL}.async_send", AsyncMock()) as send:
        await api.async_call_tool(
            llm.ToolInput(tool_name="mail_send", tool_args={"to": ["b@x.example"], "subject": "Hi", "body": "Text"})
        )
        await hass.async_block_till_done()
        send.assert_not_awaited()
    assert len(entry.runtime_data.approvals.export()) == 1


# ------------------------------------------------------------- IMAP on the wire
class FakeImap:
    """A small IMAP server (plain, on localhost) that knows XOAUTH2 the way Exchange and Gmail speak it."""

    def __init__(self) -> None:
        self.good = "access-1"
        self.challenge = False
        self.refusal = "NO AUTHENTICATE failed."
        self.tokens: list[str] = []
        self.commands: list[str] = []
        self.connections = 0
        self.port = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        writer.write(b"* OK ready\r\n")
        while line := (await reader.readline()).decode().rstrip("\r\n"):
            tag, name, *rest = line.split(" ", 2)
            self.commands.append(name)
            out = f"{tag} OK done"
            if name == "CAPABILITY":
                out = f"* CAPABILITY IMAP4rev1 AUTH=XOAUTH2 MOVE UIDPLUS\r\n{out}"
            elif name == "AUTHENTICATE":
                user, bearer, *_ = base64.b64decode(rest[0].split(" ")[1]).decode().split("\x01")
                assert user == f"user={LOGIN}"
                self.tokens.append(bearer.removeprefix("auth=Bearer "))
                if self.tokens[-1] != self.good:
                    if self.challenge:
                        writer.write(b"+ eyJzdGF0dXMiOiI0MDEifQ==\r\n")
                        assert await reader.readline() == b"\r\n"
                    out = f"{tag} {self.refusal}"
            elif name == "LIST":
                out = (
                    '* LIST (\\HasNoChildren) "/" INBOX\r\n* LIST (\\HasNoChildren) "/" "Gesendete Elemente"\r\n'
                    '* LIST (\\HasNoChildren) "/" "Gel&APY-schte Elemente"\r\n* LIST (\\HasNoChildren) "/" Archiv\r\n'
                    f'* LIST (\\HasNoChildren) "/" "Entw&APw-rfe"\r\n{out}'
                )
            elif name == "LOGOUT":
                out = f"* BYE\r\n{out}"
            writer.write(f"{out}\r\n".encode())
            if name == "LOGOUT":
                break
        writer.close()


@pytest.fixture
async def imap(socket_enabled: None) -> AsyncGenerator[FakeImap]:
    fake = FakeImap()
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    fake.port = server.sockets[0].getsockname()[1]

    def connect(**kwargs: Any) -> aioimaplib.IMAP4:
        assert (kwargs["host"], kwargs["port"]) == ("outlook.office365.com", 993)
        return aioimaplib.IMAP4(host="127.0.0.1", port=fake.port, timeout=3)

    with patch("custom_components.friedafetch.mail.aioimaplib.IMAP4_SSL", connect):
        yield fake
    server.close()


def _client(hass: HomeAssistant, valid: float = 3600) -> ICloudMail:
    entry = _entry()
    entry.add_to_hass(hass)
    mail = build_clients(hass, entry).mail
    mail._oauth._tokens = Tokens("access-1", time.time() + valid)  # type: ignore[union-attr]  # noqa: SLF001
    return mail


async def test_imap_login_and_folders(hass: HomeAssistant, imap: FakeImap, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    mail = _client(hass)
    await mail.async_mailboxes()
    assert imap.tokens == ["access-1"] and "LOGIN" not in imap.commands
    assert await mail.async_special_mailbox("sent") == "Gesendete Elemente"
    assert await mail.async_special_mailbox("trash") == "Gelöschte Elemente"
    assert await mail.async_special_mailbox("drafts") == "Entwürfe"
    assert await mail.async_special_mailbox("archive") == "Archiv"
    assert "MOVE" in mail.capabilities
    # the token is in no log, neither plain nor as it goes over the wire
    assert "access-1" not in caplog.text and xoauth2_string(LOGIN, "access-1") not in caplog.text
    await mail.async_close()


@pytest.mark.parametrize("challenge", [False, True])
async def test_token_refused_early_is_renewed(
    hass: HomeAssistant, imap: FakeImap, aioclient_mock: Any, challenge: bool
) -> None:
    imap.challenge, imap.good = challenge, "access-2"
    aioclient_mock.post(f"{BASE}/token", json=_answer("access-2"))
    mail = _client(hass)
    await mail.async_mailboxes()
    assert imap.tokens == ["access-1", "access-2"] and not mail.auth_failed
    await mail.async_close()


async def test_mailbox_refuses_for_good(hass: HomeAssistant, imap: FakeImap, aioclient_mock: Any) -> None:
    imap.good = "-"
    aioclient_mock.post(f"{BASE}/token", json=_answer("access-2"))
    mail = _client(hass)
    with pytest.raises(MailAuthError):
        await mail.async_test_login()
    assert mail.auth_failed
    with pytest.raises(MailAuthError):
        await mail.async_test_login()
    assert imap.connections == 1


async def test_busy_server_is_no_refusal(hass: HomeAssistant, imap: FakeImap, aioclient_mock: Any) -> None:
    imap.good, imap.refusal = "-", "NO [UNAVAILABLE] Server Unavailable. 15"
    aioclient_mock.post(f"{BASE}/token", json=_answer("access-2"))
    mail = _client(hass)
    with pytest.raises(MailError) as err:
        await mail.async_test_login()
    assert not isinstance(err.value, MailAuthError) and not mail.auth_failed


async def test_connection_is_renewed_when_its_token_ends(
    hass: HomeAssistant, imap: FakeImap, aioclient_mock: Any
) -> None:
    mail = _client(hass, valid=400)
    await mail.async_mailboxes(force=True)
    await mail.async_mailboxes(force=True)
    assert imap.connections == 1
    imap.good = "access-2"
    aioclient_mock.post(f"{BASE}/token", json=_answer("access-2"))
    later = time.time() + 350
    with (
        patch("custom_components.friedafetch.mail.time.time", return_value=later),
        patch("custom_components.friedafetch.microsoft.time.time", return_value=later),
    ):
        await mail.async_mailboxes(force=True)
    assert imap.connections == 2 and imap.tokens == ["access-1", "access-2"]
    await mail.async_close()


# ------------------------------------------------------------------- SMTP
async def test_smtp_uses_the_token_and_keeps_no_second_copy(hass: HomeAssistant) -> None:
    mail = _client(hass)
    with (
        patch("custom_components.friedafetch.mail.aiosmtplib.send", AsyncMock()) as send,
        patch.object(mail, "async_special_mailbox", AsyncMock(return_value="Gesendete Elemente")),
        patch.object(mail, "async_append", AsyncMock()) as append,
    ):
        result = await mail.async_send(to=["b@x.example"], subject="Hi", body="Text")
    kwargs = send.await_args.kwargs
    assert (kwargs["hostname"], kwargs["port"], kwargs["use_tls"], kwargs["start_tls"]) == (
        "smtp.office365.com", 587, False, True,
    )  # fmt: skip
    assert kwargs["username"] == LOGIN and "password" not in kwargs
    assert await kwargs["oauth_token_generator"]() == "access-1"
    append.assert_not_awaited()  # Exchange files sent mail itself
    assert result["stored_in"] == "Gesendete Elemente"


async def test_smtp_switched_off_does_not_stop_reading(hass: HomeAssistant) -> None:
    mail = _client(hass)
    refused = aiosmtplib.SMTPAuthenticationError(535, "5.7.139 SmtpClientAuthentication is disabled for the Mailbox")
    with (
        patch("custom_components.friedafetch.mail.aiosmtplib.send", AsyncMock(side_effect=refused)),
        pytest.raises(MailError, match="nothing was sent") as err,
    ):
        await mail.async_send(to=["b@x.example"], subject="Hi", body="Text")
    assert not isinstance(err.value, MailAuthError) and not mail.auth_failed


async def test_smtp_login_on_the_wire(socket_enabled: None) -> None:
    """The mail library sends our token as AUTH XOAUTH2."""
    seen: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"220 ready\r\n")
        while line := (await reader.readline()).decode().strip():
            seen.append(line)
            verb = line.split()[0].upper()
            if verb == "EHLO":
                writer.write(b"250-host\r\n250 AUTH LOGIN XOAUTH2\r\n")
            elif verb == "AUTH":
                writer.write(b"235 ok\r\n")
            elif verb == "DATA":
                writer.write(b"354 go\r\n")
                await reader.readuntil(b"\r\n.\r\n")
                writer.write(b"250 queued\r\n")
            elif verb == "QUIT":
                writer.write(b"221 bye\r\n")
                break
            else:
                writer.write(b"250 ok\r\n")
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    real = aiosmtplib.send

    async def plain(msg: Any, **kwargs: Any) -> Any:
        return await real(msg, **{**kwargs, "hostname": "127.0.0.1", "port": port, "start_tls": False})

    auth = MicrosoftAuth(None, TENANT, CLIENT, "r", tokens=Tokens("access-1", time.time() + 3600))  # type: ignore[arg-type]
    mail = ICloudMail(
        LOGIN, "", from_address=LOGIN, imap_host="h", imap_port=993, smtp_host="s", smtp_port=587,
        oauth=auth, smtp_keeps_copy=True,
    )  # fmt: skip
    with (
        patch("custom_components.friedafetch.mail.aiosmtplib.send", plain),
        patch.object(mail, "async_special_mailbox", AsyncMock(return_value=None)),
    ):
        await mail.async_send(to=["b@x.example"], subject="Hi", body="Text")
    server.close()
    assert f"AUTH XOAUTH2 {xoauth2_string(LOGIN, 'access-1')}" in seen
