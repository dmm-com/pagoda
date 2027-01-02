import datetime
import json
import os
import ssl
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.test import override_settings
from requests.exceptions import SSLError

from airone.lib.event_notification import notify_entry_create
from airone.lib.test import AironeViewTest
from entity import tasks
from entity.models import Entity
from webhook.models import Webhook


def _issue(
    common_name: str,
    issuer: tuple[x509.Certificate, ec.EllipticCurvePrivateKey] | None = None,
    is_ca: bool = False,
) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    """Issue a certificate for localhost, self-signed unless an issuer is given."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    issuer_name, issuer_key = (issuer[0].subject, issuer[1]) if issuer else (name, key)
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=is_ca,
                crl_sign=is_ca,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(issuer_key, hashes.SHA256())
    )
    return cert, key


class WebhookTLSTest(AironeViewTest):
    """Send webhooks to a real HTTPS server on localhost."""

    def setUp(self):
        super().setUp()
        self.user = self.guest_login()
        self.entity = self.create_entity(self.user, "entity")
        self.entry = self.add_entry(self.user, "item", self.entity)
        self.tmpdir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.received: list[bytes] = []

        ca = _issue("Internal CA", is_ca=True)
        self.ca_bundle = self.tmpdir / "ca.pem"
        self.ca_bundle.write_bytes(ca[0].public_bytes(serialization.Encoding.PEM))
        self.internal_ca_url = self._start_server("internal", *_issue("localhost", issuer=ca))
        self.self_signed_url = self._start_server("self-signed", *_issue("localhost"))

        # The tests decide which CA is trusted, whatever the developer has set.
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("REQUESTS_CA_BUNDLE", None)
        os.environ.pop("CURL_CA_BUNDLE", None)
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "localhost"

    def _start_server(
        self, name: str, cert: x509.Certificate, key: ec.EllipticCurvePrivateKey
    ) -> str:
        received = self.received

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                received.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(200)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        pem = self.tmpdir / f"{name}.pem"
        pem.write_bytes(
            cert.public_bytes(serialization.Encoding.PEM)
            + key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(pem)
        server = HTTPServer(("localhost", 0), Handler)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"https://localhost:{server.server_port}/"

    def _register_v1(self, url: str) -> Webhook:
        resp = self.client.post(
            f"/webhook/api/v1/set/{self.entity.id}",
            json.dumps(
                {"label": "", "webhook_url": url, "is_enabled": True, "request_headers": []}
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)
        return Webhook.objects.get(id=resp.json()["webhook_id"])

    def _register_v2(self, url: str) -> Webhook:
        name = f"v2-{Entity.objects.count()}"
        with mock.patch(
            "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
        ):
            resp = self.client.post(
                "/entity/api/v2/",
                json.dumps({"name": name, "webhooks": [{"url": url}]}),
                "application/json",
            )
        self.assertEqual(resp.status_code, 202)
        return Entity.objects.get(name=name).webhooks.get()

    def _notify(self, url: str) -> None:
        self.entity.webhooks.set(
            [Webhook.objects.create(url=url, is_enabled=True, is_verified=True)]
        )
        notify_entry_create(self.entry, self.user)

    def _assert_accepted(self, url: str) -> None:
        self.received.clear()
        self.assertTrue(self._register_v1(url).is_verified)
        self.assertTrue(self._register_v2(url).is_verified)
        self._notify(url)
        self.assertEqual(len(self.received), 3)
        self.assertEqual(json.loads(self.received[-1])["event"], "entry.create")

    def _assert_rejected(self, url: str) -> None:
        self.received.clear()
        for register in (self._register_v1, self._register_v2):
            webhook = register(url)
            self.assertFalse(webhook.is_verified)
            self.assertIn("CERTIFICATE_VERIFY_FAILED", webhook.verification_error_details or "")
        with self.assertRaises(SSLError):
            self._notify(url)
        self.assertEqual(self.received, [])

    @override_settings(WEBHOOK_VERIFY_TLS=False)
    def test_any_certificate_is_accepted_without_verification(self):
        self._assert_accepted(self.self_signed_url)
        self._assert_accepted(self.internal_ca_url)

    @override_settings(WEBHOOK_VERIFY_TLS=True)
    def test_untrusted_certificates_are_rejected_with_verification(self):
        self._assert_rejected(self.self_signed_url)
        self._assert_rejected(self.internal_ca_url)

    @override_settings(WEBHOOK_VERIFY_TLS=True)
    def test_internal_ca_can_be_trusted_with_requests_ca_bundle(self):
        with mock.patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": str(self.ca_bundle)}):
            self._assert_accepted(self.internal_ca_url)
            self._assert_rejected(self.self_signed_url)
