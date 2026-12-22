"""Verified, separately authenticated ConfigAgent forwarding database reads."""

from __future__ import annotations

import asyncio
import json
import re
import ssl
import time
from typing import Any

import aiohttp

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_FDB_ENTRIES = 65536


class NetgearFDBError(Exception):
    """A sanitized ConfigAgent transport, identity or data failure."""


class _AuthenticationError(NetgearFDBError):
    """The dedicated ConfigAgent token was rejected."""


def _mac(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    compact = re.sub(r"[:.\-]", "", value).lower()
    if re.fullmatch(r"[0-9a-f]{12}", compact) is None:
        return None
    return ":".join(compact[index : index + 2] for index in range(0, 12, 2))


def _identity(info: Any) -> dict[str, Any]:
    if not isinstance(info, dict):
        raise NetgearFDBError("ConfigAgent identity response is malformed")
    details = info.get("details")
    detail = details[0] if isinstance(details, list) and details else {}
    if not isinstance(detail, dict):
        raise NetgearFDBError("ConfigAgent identity response is malformed")
    return {
        "model": detail.get("model") or info.get("model"),
        "serial": detail.get("sn") or info.get("serialNumber"),
        "mac": _mac(info.get("mac") or info.get("macAddr")),
    }


class NetgearFDBClient:
    """Read the FDB without sharing AVUI sessions or accepting unverified TLS."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        username: str,
        password: str,
        *,
        port: int = 8443,
        ssl_context: ssl.SSLContext,
    ) -> None:
        if (
            not isinstance(ssl_context, ssl.SSLContext)
            or ssl_context.verify_mode != ssl.CERT_REQUIRED
            or not (
                ssl_context.check_hostname
                or getattr(
                    ssl_context.sslobject_class, "netgear_verified_leaf_pin", False
                )
                is True
            )
        ):
            raise ValueError("ConfigAgent requires verified TLS identity checking")
        if (
            not isinstance(host, str)
            or not host
            or any(character in host for character in "/@?#\\")
            or any(character.isspace() for character in host)
            or not isinstance(port, int)
            or isinstance(port, bool)
            or not 1 <= port <= 65535
        ):
            raise ValueError("Invalid ConfigAgent endpoint")
        self._session = session
        authority = f"[{host}]" if ":" in host and not host.startswith("[") else host
        self._base_url = f"https://{authority}:{port}/api/v1"
        self._username = username
        self._password = password
        self._ssl_context = ssl_context
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def _request(self, method: str, path: str, *, login: bool = False) -> dict:
        headers = {"Accept": "application/json"}
        if not login:
            if self._token is None:
                raise _AuthenticationError("ConfigAgent authentication is required")
            headers["Authorization"] = f"Bearer {self._token}"
        kwargs: dict[str, Any] = {
            "headers": headers,
            "ssl": self._ssl_context,
            "allow_redirects": False,
        }
        if login:
            kwargs["json"] = {
                "login": {"username": self._username, "password": self._password}
            }
        try:
            async with asyncio.timeout(15):
                response = await self._session.request(
                    method, f"{self._base_url}/{path}", **kwargs
                )
                try:
                    if response.status in (401, 403):
                        raise _AuthenticationError("ConfigAgent authentication failed")
                    if not 200 <= response.status < 300:
                        raise NetgearFDBError("ConfigAgent HTTP request failed")
                    # A single StreamReader.read(n) may return a partial chunk.
                    chunks = bytearray()
                    while chunk := await response.content.read(
                        min(65536, MAX_RESPONSE_BYTES + 1 - len(chunks))
                    ):
                        chunks.extend(chunk)
                        if len(chunks) > MAX_RESPONSE_BYTES:
                            raise NetgearFDBError("ConfigAgent response exceeds limit")
                    payload = json.loads(chunks)
                finally:
                    response.release()
        except NetgearFDBError:
            raise
        except (aiohttp.ClientError, OSError, TimeoutError):
            raise NetgearFDBError("ConfigAgent connection failed") from None
        except (ValueError, UnicodeError):
            raise NetgearFDBError("ConfigAgent response is malformed") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("resp"), dict):
            raise NetgearFDBError("ConfigAgent response envelope is malformed")
        envelope = payload["resp"]
        if envelope.get("status") != "success" or envelope.get("respCode") != 0:
            raise NetgearFDBError("ConfigAgent operation failed")
        return payload

    async def _login(self) -> None:
        self._token = None
        self._expires_at = 0.0
        payload = await self._request("POST", "login", login=True)
        login = payload.get("login")
        if not isinstance(login, dict):
            raise NetgearFDBError("ConfigAgent login response is malformed")
        token = login.get("token")
        if (
            not isinstance(token, str)
            or not token
            or len(token) > 8192
            or any(character.isspace() for character in token)
        ):
            raise NetgearFDBError("ConfigAgent login response is malformed")
        # Keep a valid issued token available to logout even if ancillary expiry
        # metadata is invalid. Actual firmware uses `expire`; the contract uses
        # `expires`. Do not invent a lifetime when neither is usable.
        self._token = token
        expires = login.get("expires", login.get("expire"))
        if (
            not isinstance(expires, int)
            or isinstance(expires, bool)
            or not 0 < expires <= 7 * 86400
        ):
            raise NetgearFDBError("ConfigAgent login response is malformed")
        self._expires_at = time.monotonic() + expires - min(30, expires / 10)

    async def async_get_entries(self, expected_identity: dict) -> list[dict]:
        """Validate the exact switch, returning only well-formed learned rows."""
        expected = {
            "model": expected_identity.get("model"),
            "serial": expected_identity.get("serial"),
            "mac": _mac(expected_identity.get("mac")),
        }
        if not all(isinstance(value, str) and value for value in expected.values()):
            raise NetgearFDBError("Expected ConfigAgent switch identity is incomplete")
        async with self._lock:
            if self._token is None or self._expires_at <= time.monotonic():
                await self._login()
            for attempt in range(2):
                try:
                    payload = await self._request("GET", "device_info")
                    info = payload.get("deviceInfo", payload.get("device_info"))
                    if _identity(info) != expected:
                        raise NetgearFDBError(
                            "ConfigAgent switch identity does not match"
                        )
                    data = await self._request("GET", "fdbs")
                    return self._entries(data)
                except _AuthenticationError:
                    self._token = None
                    self._expires_at = 0.0
                    if attempt:
                        raise NetgearFDBError(
                            "ConfigAgent authentication failed"
                        ) from None
                    await self._login()
        raise NetgearFDBError("ConfigAgent read failed")

    @staticmethod
    def _entries(payload: dict) -> list[dict]:
        rows = payload.get("fdb_entries", payload.get("fdb_stats"))
        if not isinstance(rows, list) or len(rows) > MAX_FDB_ENTRIES:
            raise NetgearFDBError("ConfigAgent FDB response is malformed")
        entries = []
        for row in rows:
            if not isinstance(row, dict):
                raise NetgearFDBError("ConfigAgent FDB row is malformed")
            mac = _mac(row.get("mac"))
            interface, vlan, entry_type = (
                row.get("interface"),
                row.get("vlanId"),
                row.get("entryType"),
            )
            if (
                mac is None
                or any(
                    type(value) is not int for value in (interface, vlan, entry_type)
                )
                or not 1 <= interface <= 2147483647
                or not 1 <= vlan <= 4094
                or not 0 <= entry_type <= 12
            ):
                raise NetgearFDBError("ConfigAgent FDB row is malformed")
            if entry_type == 1:
                entries.append(
                    {"mac": mac, "interface": interface, "vlanId": vlan, "entryType": 1}
                )
        return entries

    async def async_logout(self) -> None:
        """End only this client's ConfigAgent session and always forget its token."""
        async with self._lock:
            if self._token is None:
                return
            try:
                await self._request("POST", "logout")
            finally:
                self._token = None
                self._expires_at = 0.0
