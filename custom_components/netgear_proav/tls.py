"""Verified TLS contexts for the independent forwarding-table API."""

from __future__ import annotations

import hashlib
import hmac
import re
import ssl


def build_fdb_ssl_context(
    ca_file: str | None = None, certificate_sha256: str | None = None
) -> ssl.SSLContext:
    """Use normal PKI, or an explicit CA and leaf pin checked before HTTP."""
    context = ssl.create_default_context(cafile=ca_file or None)
    if not certificate_sha256:
        return context
    fingerprint = certificate_sha256.strip().replace(":", "").lower()
    if re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None or not ca_file:
        raise ValueError("A certificate pin requires a CA file and SHA256 fingerprint")

    class PinnedSSLObject(ssl.SSLObject):
        netgear_verified_leaf_pin = True

        def do_handshake(self) -> None:
            super().do_handshake()
            observed = hashlib.sha256(self.getpeercert(binary_form=True)).hexdigest()
            if not hmac.compare_digest(observed, fingerprint):
                raise ssl.SSLCertVerificationError(
                    "FDB certificate fingerprint mismatch"
                )

    # SSLContext.sslobject_class is the public asyncio TLS extension point.
    # Chain and validity checks remain mandatory; the exact pin replaces hostname
    # matching and is enforced before the transport can send authentication.
    context.check_hostname = False
    context.sslobject_class = PinnedSSLObject
    return context
