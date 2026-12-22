"""Exercise TLS identity checks before an HTTP authentication body is sent."""

import asyncio
import datetime
import hashlib
import ssl

import aiohttp
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from custom_components.netgear_proav.tls import build_fdb_ssl_context


def certificate(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "switch.example.test")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("switch.example.test")]),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    ca = tmp_path / "switch.pem"
    private = tmp_path / "key.pem"
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    private.chmod(0o600)
    return (
        ca,
        private,
        hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("correct_pin", [True, False])
async def test_exact_pin_checked_before_authentication_body(tmp_path, correct_pin):
    ca, private, digest = certificate(tmp_path)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(ca, private)
    received = []

    async def receive(reader, writer):
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            received.append(await reader.readexactly(length))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(receive, "127.0.0.1", 0, ssl=server_context)
    port = server.sockets[0].getsockname()[1]
    context = build_fdb_ssl_context(str(ca), digest if correct_pin else "0" * 64)
    assert context.verify_mode == ssl.CERT_REQUIRED
    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False)) as session:
            if correct_pin:
                async with session.post(
                    f"https://127.0.0.1:{port}",
                    json={"password": "test-only-sentinel"},
                    ssl=context,
                ) as response:
                    assert response.status == 200
                assert b"test-only-sentinel" in received[0]
            else:
                with pytest.raises((aiohttp.ClientError, ssl.SSLError)):
                    await session.post(
                        f"https://127.0.0.1:{port}",
                        json={"password": "test-only-sentinel"},
                        ssl=context,
                    )
                assert received == []
    finally:
        server.close()
        await server.wait_closed()


def test_default_tls_and_invalid_pin():
    context = build_fdb_ssl_context()
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    with pytest.raises(ValueError):
        build_fdb_ssl_context(certificate_sha256="0" * 64)
