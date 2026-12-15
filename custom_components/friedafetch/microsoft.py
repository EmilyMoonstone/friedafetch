"""Sign-in with Microsoft (OAuth 2.0 device code flow) for the mailboxes of Microsoft 365.

Microsoft takes no passwords for IMAP and SMTP any more. The user registers an app of their own in Microsoft Entra (a
public client: there is no secret), signs in once at microsoft.com/devicelogin with a code Frieda shows, and Frieda
gets a refresh token. From it come the access tokens, which are valid for about an hour and are kept in memory only.

Microsoft hands out a new refresh token with most renewals; the newest one is stored in the config entry. Tokens are
never logged, and of Microsoft's error texts only the first line is shown (the rest are ids of the request).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

CONF_TENANT = "tenant"
CONF_CLIENT_ID = "client_id"
CONF_REFRESH_TOKEN = "refresh_token"  # noqa: S105 - key, not a secret  # nosec B105

AUTHORITY = "https://login.microsoftonline.com"
SCOPES = (
    "https://outlook.office.com/IMAP.AccessAsUser.All",
    "https://outlook.office.com/SMTP.Send",
    "offline_access",
)
DEVICE_LOGIN_URL = "https://microsoft.com/devicelogin"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
MIN_VALIDITY = 5 * 60  # a token that ends sooner is renewed before it is used
HTTP_TIMEOUT = 30

# OAuth errors only a person can clear up: the sign-in was revoked, has expired or lacks a permission, the app is gone
_REFUSED = frozenset(
    {
        "invalid_grant",
        "interaction_required",
        "consent_required",
        "login_required",
        "invalid_client",
        "unauthorized_client",
    }
)
_AADSTS_RE = re.compile(r"AADSTS(\d+)")
_TENANT_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
_CLIENT_ID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


class MicrosoftError(Exception):
    """Microsoft's sign-in service did not answer or answered with an error."""

    def __init__(self, message: str, *, error: str = "", aadsts: str = "") -> None:
        super().__init__(message)
        self.error = error
        self.aadsts = aadsts  # Microsoft's own number of the error, e.g. "7000218"


class SignInRefused(MicrosoftError):
    """Microsoft wants the user to sign in again; trying again without them is pointless."""


@dataclass(frozen=True, slots=True)
class DeviceCode:
    """What the user enters at Microsoft, and what Frieda asks with whether they have done so."""

    user_code: str
    verification_uri: str
    device_code: str = field(repr=False)
    interval: int = 5
    expires_in: int = 900


@dataclass(frozen=True, slots=True)
class Tokens:
    access_token: str = field(repr=False)
    expires_at: float  # time.time()
    refresh_token: str | None = field(default=None, repr=False)


def valid_tenant(value: str) -> bool:
    """A tenant id or a domain: it becomes part of the address the sign-in goes to."""
    return bool(_TENANT_RE.fullmatch(value)) and ".." not in value


def valid_client_id(value: str) -> bool:
    return bool(_CLIENT_ID_RE.fullmatch(value))


async def _post(session: aiohttp.ClientSession, tenant: str, endpoint: str, form: dict[str, str]) -> dict[str, Any]:
    """POST a form to the tenant's sign-in service; an error answer raises."""
    if not valid_tenant(tenant):
        raise MicrosoftError("Invalid tenant")
    try:
        async with session.post(
            f"{AUTHORITY}/{tenant}/oauth2/v2.0/{endpoint}",
            data=form,
            timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT),
            allow_redirects=False,
        ) as response:
            status = response.status
            data = await response.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise MicrosoftError(f"Microsoft's sign-in service is not reachable: {err.__class__.__name__}") from err
    if not isinstance(data, dict):
        raise MicrosoftError(f"Unexpected answer from Microsoft's sign-in service (HTTP {status})")
    error = str(data.get("error") or "")
    if status == 200 and not error:
        return data
    lines = str(data.get("error_description") or "").splitlines()
    text = (lines[0] if lines else error or f"HTTP {status}").split(" Trace ID:")[0].strip()[:300]
    number = _AADSTS_RE.search(text)
    kind = SignInRefused if error in _REFUSED else MicrosoftError
    raise kind(text, error=error, aadsts=number.group(1) if number else "")


def _tokens(data: dict[str, Any]) -> Tokens:
    token = data.get("access_token")
    if not isinstance(token, str) or not token:
        raise MicrosoftError("Microsoft's answer holds no access token")
    try:
        lifetime = int(data.get("expires_in") or 0)
    except (TypeError, ValueError):
        lifetime = 0
    refresh = data.get("refresh_token")
    return Tokens(token, time.time() + lifetime, refresh if isinstance(refresh, str) and refresh else None)


async def async_request_device_code(session: aiohttp.ClientSession, tenant: str, client_id: str) -> DeviceCode:
    """Start a sign-in: the code the user enters at Microsoft."""
    data = await _post(session, tenant, "devicecode", {"client_id": client_id, "scope": " ".join(SCOPES)})
    try:
        uri = str(data.get("verification_uri") or DEVICE_LOGIN_URL)
        return DeviceCode(
            user_code=str(data["user_code"]),
            verification_uri=uri if uri.startswith("https://") else DEVICE_LOGIN_URL,
            device_code=str(data["device_code"]),
            interval=max(1, int(data.get("interval") or 5)),
            expires_in=int(data.get("expires_in") or 900),
        )
    except (KeyError, TypeError, ValueError) as err:
        raise MicrosoftError("Unexpected answer from Microsoft's sign-in service") from err


async def async_wait_for_sign_in(
    session: aiohttp.ClientSession, tenant: str, client_id: str, code: DeviceCode
) -> Tokens:
    """Ask until the user has signed in, declined, or the code has expired."""
    interval = code.interval
    deadline = time.monotonic() + code.expires_in
    while time.monotonic() < deadline:
        await asyncio.sleep(interval)
        try:
            data = await _post(
                session,
                tenant,
                "token",
                {"grant_type": DEVICE_GRANT, "client_id": client_id, "device_code": code.device_code},
            )
        except MicrosoftError as err:
            if err.error == "slow_down":
                interval += 5
            elif err.error and err.error != "authorization_pending":
                raise
            # without an OAuth error the service was not reachable for a moment: keep asking
            continue
        tokens = _tokens(data)
        if tokens.refresh_token is None:
            raise MicrosoftError("Microsoft's answer holds no refresh token")
        return tokens
    raise MicrosoftError("The code has expired", error="expired_token")


async def async_refresh(session: aiohttp.ClientSession, tenant: str, client_id: str, refresh_token: str) -> Tokens:
    """A new access token (and usually a new refresh token)."""
    return _tokens(
        await _post(
            session,
            tenant,
            "token",
            {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh_token,
                "scope": " ".join(SCOPES),
            },
        )
    )


class MicrosoftAuth:
    """The access token of one account, renewed in time; all connections of the account share it."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        tenant: str,
        client_id: str,
        refresh_token: str,
        *,
        tokens: Tokens | None = None,
        on_new_refresh_token: Callable[[str, str], None] | None = None,
    ) -> None:
        self._session = session
        self._tenant = tenant
        self._client_id = client_id
        self._refresh_token = refresh_token
        self._tokens = tokens
        self._on_new_refresh_token = on_new_refresh_token  # (old, new)
        self._lock = asyncio.Lock()

    @property
    def expires_at(self) -> float:
        """When the current access token ends (time.time(); 0 without one)."""
        return self._tokens.expires_at if self._tokens else 0.0

    async def async_access_token(self, *, rejected: str | None = None) -> str:
        """An access token valid for at least five more minutes.

        rejected: a token the mail server refused although it should still be valid; it is replaced, unless another
        connection has done so in the meantime.
        """
        async with self._lock:
            current = self._tokens
            if (
                current is not None
                and current.access_token != rejected
                and current.expires_at - time.time() >= MIN_VALIDITY
            ):
                return current.access_token
            new = await async_refresh(self._session, self._tenant, self._client_id, self._refresh_token)
            self._tokens = new
            if new.refresh_token and new.refresh_token != self._refresh_token:
                old, self._refresh_token = self._refresh_token, new.refresh_token
                if self._on_new_refresh_token is not None:
                    self._on_new_refresh_token(old, new.refresh_token)
            _LOGGER.debug("Microsoft access token renewed")
            return new.access_token
