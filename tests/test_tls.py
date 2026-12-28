"""The portal leaves out its intermediate certificate, the integration adds it."""

import ssl
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone

try:
    import certifi  # noqa: F401
except ImportError:  # any readable certificate file will do for these tests
    stub = types.ModuleType("certifi")
    stub.where = lambda: str(PEM)
    sys.modules["certifi"] = stub

from fakes import PACKAGE_DIR, load

PEM = PACKAGE_DIR / "digicert_global_g2_tls_2020_ca1.pem"
tls = load("tls")


def common_names(context: ssl.SSLContext) -> set[str]:
    return {
        value
        for cert in context.get_ca_certs()
        for group in cert["subject"]
        for key, value in group
        if key == "commonName"
    }


class PortalCertificate(unittest.TestCase):
    def test_the_missing_intermediate_is_trusted(self):
        context = tls.create_ssl_context()
        self.assertIn("DigiCert Global G2 TLS RSA SHA256 2020 CA1", common_names(context))

    def test_checking_stays_switched_on(self):
        context = tls.create_ssl_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_every_call_builds_its_own_context(self):
        self.assertIsNot(tls.create_ssl_context(), tls.create_ssl_context())

    def test_the_bundled_certificate_is_not_about_to_expire(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=str(PEM))
        (cert,) = context.get_ca_certs()
        ends = datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), timezone.utc)
        self.assertGreater(ends, datetime.now(timezone.utc) + timedelta(days=180))


if __name__ == "__main__":
    unittest.main()
