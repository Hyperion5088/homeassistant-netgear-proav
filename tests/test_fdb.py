"""ConfigAgent authentication, verified transport and identity-bound FDB reads."""

import json
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from custom_components.netgear_proav.fdb import NetgearFDBClient, NetgearFDBError

IDENTITY = {
    "model": "M4250-Test",
    "serial": "SYNTHETIC-001",
    "mac": "00:11:22:33:44:55",
}
ROW = {"mac": "AA-BB-CC-DD-EE-FF", "interface": 12, "vlanId": 10, "entryType": 1}


def response(payload=None, *, status=200, raw=None):
    body = json.dumps(payload).encode() if raw is None else raw
    return SimpleNamespace(
        status=status,
        content=SimpleNamespace(read=AsyncMock(side_effect=[body, b""])),
        release=Mock(),
    )


def envelope(**values):
    return {"resp": {"status": "success", "respCode": 0}, **values}


def login(token="synthetic-token"):
    return response(envelope(login={"token": token, "expires": 86400}))


def device(**overrides):
    identity = {**IDENTITY, **overrides}
    return response(
        envelope(
            deviceInfo={
                "details": [{"model": identity["model"], "sn": identity["serial"]}],
                "mac": identity["mac"],
            }
        )
    )


def make_client(*responses):
    session = SimpleNamespace(request=AsyncMock(side_effect=responses))
    context = ssl.create_default_context()
    return (
        NetgearFDBClient(
            session,
            "switch.example.test",
            "api-user",
            "synthetic-secret",
            ssl_context=context,
        ),
        session,
        context,
    )


@pytest.mark.asyncio
async def test_verified_bearer_transport_identity_filter_and_logout():
    client, session, context = make_client(
        login(),
        device(),
        response(
            envelope(
                fdb_entries=[ROW, {**ROW, "entryType": 2}, {**ROW, "entryType": 7}]
            )
        ),
        response(envelope()),
    )
    assert await client.async_get_entries(IDENTITY) == [
        {**ROW, "mac": "aa:bb:cc:dd:ee:ff"}
    ]
    await client.async_logout()
    calls = session.request.call_args_list
    assert [call.args[1].rsplit("/", 1)[1] for call in calls] == [
        "login",
        "device_info",
        "fdbs",
        "logout",
    ]
    assert calls[0].kwargs["json"] == {
        "login": {"username": "api-user", "password": "synthetic-secret"}
    }
    assert "Authorization" not in calls[0].kwargs["headers"]
    for call in calls:
        assert call.kwargs["ssl"] is context
        assert call.kwargs["allow_redirects"] is False
        assert call.args[1].startswith("https://switch.example.test:8443/api/v1/")
        assert "session" not in call.kwargs["headers"]
        assert "auth" not in call.kwargs
    assert all(
        call.kwargs["headers"]["Authorization"] == "Bearer synthetic-token"
        for call in calls[1:]
    )
    assert client._token is None
    await client.async_logout()
    assert session.request.call_count == 4


@pytest.mark.asyncio
async def test_documented_identity_shape_empty_fdb_and_token_reuse():
    identity = response(
        envelope(
            device_info={
                "model": IDENTITY["model"],
                "serialNumber": IDENTITY["serial"],
                "macAddr": IDENTITY["mac"],
            }
        )
    )
    client, session, _ = make_client(
        login(),
        identity,
        response(envelope(fdb_stats=[])),
        device(),
        response(envelope(fdb_entries=[])),
    )
    assert await client.async_get_entries(IDENTITY) == []
    assert await client.async_get_entries(IDENTITY) == []
    assert session.request.call_count == 5


@pytest.mark.parametrize(
    "field,value",
    [
        ("model", "wrong-model"),
        ("serial", "wrong-serial"),
        ("mac", "00:11:22:33:44:66"),
    ],
)
@pytest.mark.asyncio
async def test_mismatched_identity_never_reads_fdb(field, value):
    client, session, _ = make_client(login(), device(**{field: value}))
    with pytest.raises(NetgearFDBError, match="identity does not match"):
        await client.async_get_entries(IDENTITY)
    assert session.request.call_count == 2


@pytest.mark.asyncio
async def test_missing_expected_identity_never_authenticates():
    client, session, _ = make_client()
    with pytest.raises(NetgearFDBError, match="identity is incomplete"):
        await client.async_get_entries({"model": IDENTITY["model"]})
    session.request.assert_not_called()


@pytest.mark.asyncio
async def test_authentication_retry_once_revalidates_identity():
    client, session, _ = make_client(
        login(),
        device(),
        response(status=401),
        login("renewed"),
        device(),
        response(envelope(fdb_entries=[])),
    )
    assert await client.async_get_entries(IDENTITY) == []
    assert session.request.call_count == 6
    assert (
        session.request.call_args_list[-1].kwargs["headers"]["Authorization"]
        == "Bearer renewed"
    )
    failing, failing_session, _ = make_client(
        login(), response(status=403), login("renewed"), response(status=401)
    )
    with pytest.raises(NetgearFDBError, match="authentication failed"):
        await failing.async_get_entries(IDENTITY)
    assert failing_session.request.call_count == 4
    assert failing._token is None


@pytest.mark.asyncio
async def test_expired_token_is_renewed():
    client, session, _ = make_client(
        login(),
        device(),
        response(envelope(fdb_entries=[])),
        login("renewed"),
        device(),
        response(envelope(fdb_entries=[])),
    )
    await client.async_get_entries(IDENTITY)
    client._expires_at = 0
    await client.async_get_entries(IDENTITY)
    assert session.request.call_count == 6


@pytest.mark.parametrize(
    "payload",
    [
        envelope(),
        envelope(fdb_entries={}),
        envelope(fdb_entries=[None]),
        envelope(fdb_entries=[{**ROW, "interface": "12"}]),
        envelope(fdb_entries=[{**ROW, "vlanId": 4095}]),
        envelope(fdb_entries=[{**ROW, "interface": 0}]),
        envelope(fdb_entries=[{**ROW, "mac": "not-a-mac"}]),
        envelope(fdb_entries=[{**ROW, "entryType": True}]),
        envelope(fdb_entries=[{**ROW, "entryType": 99}]),
        {"resp": {"status": "failure", "respCode": 1}, "fdb_entries": []},
        {"fdb_entries": []},
    ],
)
@pytest.mark.asyncio
async def test_invalid_data_is_failure_not_empty_success(payload):
    client, _, _ = make_client(login(), device(), response(payload))
    with pytest.raises(NetgearFDBError):
        await client.async_get_entries(IDENTITY)


@pytest.mark.asyncio
async def test_response_limits_malformed_json_and_sanitized_transport(monkeypatch):
    import custom_components.netgear_proav.fdb as module

    monkeypatch.setattr(module, "MAX_FDB_ENTRIES", 1)
    client, _, _ = make_client(
        login(), device(), response(envelope(fdb_entries=[ROW, ROW]))
    )
    with pytest.raises(NetgearFDBError):
        await client.async_get_entries(IDENTITY)
    broken, _, _ = make_client(response(raw=b"not json"))
    with pytest.raises(NetgearFDBError, match="malformed"):
        await broken.async_get_entries(IDENTITY)
    oversized, _, _ = make_client(response(raw=b"x" * 101))
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", 100)
    with pytest.raises(NetgearFDBError, match="exceeds limit"):
        await oversized.async_get_entries(IDENTITY)
    failed, _, _ = make_client(aiohttp.ClientError("synthetic-secret synthetic-token"))
    with pytest.raises(NetgearFDBError) as error:
        await failed.async_get_entries(IDENTITY)
    assert str(error.value) == "ConfigAgent connection failed"
    assert error.value.__suppress_context__


@pytest.mark.asyncio
async def test_redirect_and_logout_failure_do_not_leak_or_keep_token():
    client, session, _ = make_client(response(status=302))
    with pytest.raises(NetgearFDBError, match="HTTP request failed"):
        await client.async_get_entries(IDENTITY)
    assert session.request.call_count == 1
    client, _, _ = make_client(
        login(), device(), response(envelope(fdb_entries=[])), response(status=500)
    )
    await client.async_get_entries(IDENTITY)
    with pytest.raises(NetgearFDBError):
        await client.async_logout()
    assert client._token is None


def test_unverified_tls_is_rejected_before_transport():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with pytest.raises(ValueError, match="verified TLS"):
        NetgearFDBClient(
            SimpleNamespace(),
            "switch.example.test",
            "user",
            "pass",
            ssl_context=context,
        )


def test_hostname_off_requires_verified_leaf_pin_marker():
    context = ssl.create_default_context()
    context.check_hostname = False
    with pytest.raises(ValueError, match="verified TLS"):
        NetgearFDBClient(
            SimpleNamespace(),
            "switch.example.test",
            "user",
            "pass",
            ssl_context=context,
        )

    class VerifiedLeafPin(ssl.SSLObject):
        netgear_verified_leaf_pin = True

    context.sslobject_class = VerifiedLeafPin
    NetgearFDBClient(
        SimpleNamespace(), "switch.example.test", "user", "pass", ssl_context=context
    )
    context.verify_mode = ssl.CERT_NONE
    with pytest.raises(ValueError, match="verified TLS"):
        NetgearFDBClient(
            SimpleNamespace(),
            "switch.example.test",
            "user",
            "pass",
            ssl_context=context,
        )


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"token": "", "expires": 86400},
        {"token": "synthetic-token", "expires": 0},
        {"token": "synthetic-token", "expires": "86400"},
        {"token": "bad\r\ntoken", "expires": 86400},
    ],
)
@pytest.mark.asyncio
async def test_malformed_login_never_becomes_authenticated(data):
    client, session, _ = make_client(response(envelope(login=data)))
    with pytest.raises(NetgearFDBError, match="login response is malformed"):
        await client.async_get_entries(IDENTITY)
    assert client._expires_at == 0
    assert client._token == (
        "synthetic-token"
        if isinstance(data, dict) and data.get("token") == "synthetic-token"
        else None
    )
    assert session.request.call_count == 1


@pytest.mark.asyncio
async def test_actual_expire_alias_and_invalid_expiry_cleanup():
    client, _, _ = make_client(
        response(envelope(login={"token": "synthetic-token", "expire": 86400})),
        device(), response(envelope(fdb_entries=[])), response(envelope()),
    )
    assert await client.async_get_entries(IDENTITY) == []
    await client.async_logout()
    assert client._token is None

    malformed, session, _ = make_client(
        response(envelope(login={"token": "synthetic-token", "expire": "bad"})),
        response(envelope()),
    )
    with pytest.raises(NetgearFDBError, match="login response is malformed"):
        await malformed.async_get_entries(IDENTITY)
    assert malformed._token == "synthetic-token"
    await malformed.async_logout()
    assert session.request.call_args.args[1].endswith("/logout")
    assert session.request.call_args.kwargs["headers"]["Authorization"] == "Bearer synthetic-token"
    assert malformed._token is None


@pytest.mark.asyncio
async def test_streamed_response_reads_until_eof_and_releases():
    streamed = response()
    body = json.dumps(envelope(fdb_entries=[])).encode()
    streamed.content.read.side_effect = [body[:7], body[7:], b""]
    client, _, _ = make_client(login(), device(), streamed)
    assert await client.async_get_entries(IDENTITY) == []
    assert streamed.content.read.call_count == 3
    streamed.release.assert_called_once()
