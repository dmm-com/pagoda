import datetime
import json
import os
import ssl
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.conf import settings
from django.test import override_settings
from requests.exceptions import SSLError

from airone.lib.event_notification import (
    notify_entry_create,
    notify_entry_delete,
    notify_entry_update,
)
from airone.lib.test import AironeViewTest
from entity.models import Entity
from entry.models import Entry
from webhook.models import Webhook


class EventNotificationTest(AironeViewTest):
    def setUp(self):
        super(EventNotificationTest, self).setUp()
        self.user = self.guest_login()
        self.entity = Entity.objects.create(name="test-entity", created_user=self.user)
        self.entry = Entry.objects.create(name="e", schema=self.entity, created_user=self.user)

        self.webhook = Webhook.objects.create(
            **{
                "url": "https://example.com",
                "headers": [{"header_key": "Content-Type", "header_value": "application/json"}],
                "is_enabled": True,
                "is_verified": True,
            }
        )

        self.entity.webhooks.add(self.webhook)

        # clear data which is used in individual tests
        self._test_data = {}

    @mock.patch("airone.lib.event_notification.requests")
    def test_notify_entry_create(self, mock_requests):
        def side_effect(url, data, headers, verify):
            self._test_data["is_post_called"] = True
            self.assertEqual(url, "https://example.com")
            self.assertEqual(headers, {"Content-Type": "application/json"})
            self.assertEqual(json.loads(data)["event"], "entry.create")
            self.assertEqual(json.loads(data)["data"], self.entry.to_dict(self.user))
            self.assertEqual(json.loads(data)["user"], self.user.username)
            self.assertEqual(verify, settings.WEBHOOK_VERIFY_TLS)

        # call notification method and check response
        mock_requests.post.side_effect = side_effect
        notify_entry_create(self.entry, self.user)

        # check side effect is called
        self.assertTrue(self._test_data["is_post_called"])

    @mock.patch("airone.lib.event_notification.requests")
    def test_notify_entry_update(self, mock_requests):
        def side_effect(url, data, headers, verify):
            self._test_data["is_post_called"] = True
            self.assertEqual(json.loads(data)["event"], "entry.update")
            self.assertEqual(json.loads(data)["data"], self.entry.to_dict(self.user))
            self.assertEqual(json.loads(data)["user"], self.user.username)

        # call notification method and check response
        mock_requests.post.side_effect = side_effect
        notify_entry_update(self.entry, self.user)

        # check side effect is called
        self.assertTrue(self._test_data["is_post_called"])

    @mock.patch("airone.lib.event_notification.requests")
    def test_notify_entry_delete(self, mock_requests):
        def side_effect(url, data, headers, verify):
            self._test_data["is_post_called"] = True
            self.assertEqual(json.loads(data)["event"], "entry.delete")
            self.assertEqual(json.loads(data)["data"], self.entry.to_dict(self.user))
            self.assertEqual(json.loads(data)["user"], self.user.username)

        # call notification method and check response
        mock_requests.post.side_effect = side_effect
        notify_entry_delete(self.entry, self.user)

        # check side effect is called
        self.assertTrue(self._test_data["is_post_called"])

    @mock.patch("airone.lib.event_notification.requests")
    def test_notify_event_when_webhook_is_unabled(self, mock_requests):
        def side_effect(url, data, headers, verify):
            self._test_data["is_post_called"] = True

        # disable registred webhook instance
        self.webhook.is_enabled = False
        self.webhook.save()

        # call notification method and check response
        mock_requests.post.side_effect = side_effect
        notify_entry_create(self.entry, self.user)

        # check side effect is not called
        self.assertFalse("is_post_called" in self._test_data)

    @mock.patch("airone.lib.event_notification.requests")
    def test_notify_event_when_webhook_is_unverified(self, mock_requests):
        def side_effect(url, data, headers, verify):
            self._test_data["is_post_called"] = True

        # disable registred webhook instance
        self.webhook.is_verified = False
        self.webhook.save()

        # call notification method and check response
        mock_requests.post.side_effect = side_effect
        notify_entry_create(self.entry, self.user)

        # check side effect is not called
        self.assertFalse("is_post_called" in self._test_data)

    @mock.patch("airone.lib.event_notification.requests")
    def test_notify_event_when_webhook_flag_is_disabled(self, mock_requests):
        def side_effect(url, data, headers, verify):
            self._test_data["is_post_called"] = True

        # call notification method and check response
        mock_requests.post.side_effect = side_effect

        try:
            settings.AIRONE_FLAGS = {"WEBHOOK": False}
            notify_entry_create(self.entry, self.user)
        finally:
            settings.AIRONE_FLAGS = {"WEBHOOK": True}

        # check side effect is not called
        self.assertFalse(self._test_data.get("is_post_called", None))

    def test_tls_certificate_is_verified_only_when_enabled(self):
        # A self-signed certificate, which also plays the role of an internal CA
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
        now = datetime.datetime.now(datetime.UTC)
        cert = (
            x509.CertificateBuilder(name, name, key.public_key(), x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
            .sign(key, hashes.SHA256())
        )
        pem_file = self.enterContext(tempfile.NamedTemporaryFile())
        pem_file.write(cert.public_bytes(serialization.Encoding.PEM))
        pem_file.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        pem_file.flush()

        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(pem_file.name)
        server = self.enterContext(HTTPServer(("localhost", 0), Handler))
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        self.webhook.url = "https://localhost:%d" % server.server_port
        self.webhook.save()

        env = {"NO_PROXY": "localhost", "no_proxy": "localhost", "CURL_CA_BUNDLE": ""}
        with mock.patch.dict(os.environ, env | {"REQUESTS_CA_BUNDLE": ""}):
            with override_settings(WEBHOOK_VERIFY_TLS=False):
                notify_entry_create(self.entry, self.user)
            self.assertEqual(len(received), 1)

            with override_settings(WEBHOOK_VERIFY_TLS=True), self.assertRaises(SSLError):
                notify_entry_create(self.entry, self.user)
            self.assertEqual(len(received), 1)

        with mock.patch.dict(os.environ, env | {"REQUESTS_CA_BUNDLE": pem_file.name}):
            with override_settings(WEBHOOK_VERIFY_TLS=True):
                notify_entry_create(self.entry, self.user)
            self.assertEqual(len(received), 2)
