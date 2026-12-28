"""TLS for the customer portal.

The portal does not send its intermediate certificate. Browsers fetch it on
their own, Python does not and rejects the connection. The missing certificate
is therefore part of this integration (DigiCert's public "Global G2 TLS RSA
SHA256 2020 CA1", valid until March 2031). Checking stays fully switched on, and
once the portal sends the complete chain the extra certificate does no harm.
"""

from __future__ import annotations

import ssl
from pathlib import Path

import certifi

_INTERMEDIATE = Path(__file__).with_name("digicert_global_g2_tls_2020_ca1.pem")


def create_ssl_context() -> ssl.SSLContext:
    """Build the context. Reads files, so call it in the executor."""
    context = ssl.create_default_context(cafile=certifi.where())
    context.load_verify_locations(cafile=str(_INTERMEDIATE))
    return context
