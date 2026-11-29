import hashlib
import hmac
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from .coa import (
    COA_PORT,
    DISCONNECT_ACK,
    DISCONNECT_REQUEST,
    MESSAGE_AUTHENTICATOR,
    RadiusCoAError,
    build_disconnect_request,
    disconnect_session,
)


class RadiusDisconnectTests(SimpleTestCase):
    def setUp(self):
        self.router = SimpleNamespace(
            radius_vpn_address='10.77.0.2',
            radius_shared_secret='router-secret',
            radius_nas_identifier=SimpleNamespace(hex='a1b2c3'),
        )
        self.session = SimpleNamespace(
            mikrotik_username='AA:BB:CC:DD:EE:FF',
            radius_session_id='hotspot-session-123',
        )

    def test_disconnect_request_has_expected_session_attributes_and_authenticator(self):
        packet, request_authenticator = build_disconnect_request(
            self.router,
            self.session,
            identifier=17,
        )
        self.assertEqual(packet[0], DISCONNECT_REQUEST)
        self.assertEqual(packet[1], 17)
        self.assertEqual(int.from_bytes(packet[2:4], 'big'), len(packet))
        self.assertEqual(packet[4:20], request_authenticator)
        self.assertIn(b'logicisp-a1b2c3', packet)
        self.assertIn(b'hotspot-session-123', packet)

        attrs = packet[20:]
        message_authenticator_offset = attrs.index(bytes((MESSAGE_AUTHENTICATOR, 18)))
        zeroed = attrs[:message_authenticator_offset + 2] + bytes(16)
        expected_message_authenticator = hmac.new(
            b'router-secret',
            packet[:4] + bytes(16) + zeroed,
            hashlib.md5,
        ).digest()
        self.assertEqual(
            attrs[message_authenticator_offset + 2:message_authenticator_offset + 18],
            expected_message_authenticator,
        )
        expected_request_authenticator = hashlib.md5(
            packet[:4] + bytes(16) + attrs + b'router-secret',
        ).digest()
        self.assertEqual(request_authenticator, expected_request_authenticator)

    @patch('apps.mikrotik.coa.socket.socket')
    @patch('apps.mikrotik.coa.secrets.randbelow', return_value=21)
    def test_disconnect_sends_to_router_and_checks_signed_ack(self, _randbelow, socket_factory):
        client = socket_factory.return_value.__enter__.return_value

        def signed_ack(_size):
            request = client.sendto.call_args.args[0]
            header = bytes((DISCONNECT_ACK, request[1], 0, 20))
            response_authenticator = hashlib.md5(
                header + request[4:20] + b'router-secret',
            ).digest()
            return header + response_authenticator, ('10.77.0.2', COA_PORT)

        client.recvfrom.side_effect = signed_ack

        self.assertTrue(disconnect_session(self.router, self.session))
        client.sendto.assert_called_once()
        self.assertEqual(client.sendto.call_args.args[1], ('10.77.0.2', COA_PORT))

    def test_disconnect_rejects_missing_radius_session_identity(self):
        self.session.radius_session_id = ''
        with self.assertRaisesMessage(RadiusCoAError, 'missing its RADIUS identity'):
            build_disconnect_request(self.router, self.session)
