import hashlib
import hmac
import ipaddress
import secrets
import socket


DISCONNECT_REQUEST = 40
DISCONNECT_ACK = 41
DISCONNECT_NAK = 42
MESSAGE_AUTHENTICATOR = 80
COA_PORT = 1700
MAX_PACKET_SIZE = 4096


class RadiusCoAError(Exception):
    pass


def _attribute(kind, value):
    if len(value) > 253:
        raise RadiusCoAError('RADIUS Disconnect-Message attribute is too long.')
    return bytes((kind, len(value) + 2)) + value


def _text_attribute(kind, value):
    value = str(value)
    if not value or '\0' in value:
        raise RadiusCoAError('RADIUS Disconnect-Message requires valid session attributes.')
    return _attribute(kind, value.encode('utf-8'))


def build_disconnect_request(router, session, identifier=None):
    try:
        nas_ip = ipaddress.IPv4Address(router.radius_vpn_address).packed
    except ipaddress.AddressValueError as exc:
        raise RadiusCoAError('The router has no valid private RADIUS address.') from exc
    if not router.radius_shared_secret:
        raise RadiusCoAError('The router has no RADIUS shared secret.')
    if not session.radius_session_id or not session.mikrotik_username:
        raise RadiusCoAError('The active session is missing its RADIUS identity.')

    attributes = b''.join((
        _text_attribute(1, session.mikrotik_username),
        _attribute(4, nas_ip),
        _text_attribute(32, f'logicisp-{router.radius_nas_identifier.hex}'),
        _text_attribute(44, session.radius_session_id),
        _attribute(MESSAGE_AUTHENTICATOR, bytes(16)),
    ))
    identifier = secrets.randbelow(256) if identifier is None else identifier
    length = 20 + len(attributes)
    header = bytes((DISCONNECT_REQUEST, identifier)) + length.to_bytes(2, 'big')
    zero_authenticator = bytes(16)
    secret = router.radius_shared_secret.encode('utf-8')

    message_authenticator = hmac.new(
        secret,
        header + zero_authenticator + attributes,
        hashlib.md5,
    ).digest()
    attributes = attributes[:-18] + _attribute(MESSAGE_AUTHENTICATOR, message_authenticator)
    request_authenticator = hashlib.md5(
        header + zero_authenticator + attributes + secret,
    ).digest()
    return header + request_authenticator + attributes, request_authenticator


def _validate_response(packet, identifier, request_authenticator, secret):
    if len(packet) < 20:
        raise RadiusCoAError('The router returned a malformed RADIUS response.')
    code, response_identifier = packet[0], packet[1]
    length = int.from_bytes(packet[2:4], 'big')
    if length < 20 or length > len(packet) or response_identifier != identifier:
        raise RadiusCoAError('The router returned a mismatched RADIUS response.')
    packet = packet[:length]
    expected = hashlib.md5(
        packet[:4] + request_authenticator + packet[20:] + secret,
    ).digest()
    if not hmac.compare_digest(packet[4:20], expected):
        raise RadiusCoAError('The router returned an invalid RADIUS response authenticator.')
    attributes = packet[20:]
    offset = 0
    while offset < len(attributes):
        if offset + 2 > len(attributes):
            raise RadiusCoAError('The router returned malformed RADIUS response attributes.')
        attribute_length = attributes[offset + 1]
        if attribute_length < 2 or offset + attribute_length > len(attributes):
            raise RadiusCoAError('The router returned malformed RADIUS response attributes.')
        if attributes[offset] == MESSAGE_AUTHENTICATOR:
            if attribute_length != 18:
                raise RadiusCoAError('The router returned a malformed Message-Authenticator.')
            zeroed_attributes = (
                attributes[:offset + 2] + bytes(16)
                + attributes[offset + attribute_length:]
            )
            message_authenticator = hmac.new(
                secret,
                packet[:4] + request_authenticator + zeroed_attributes,
                hashlib.md5,
            ).digest()
            if not hmac.compare_digest(attributes[offset + 2:offset + 18], message_authenticator):
                raise RadiusCoAError('The router returned an invalid Message-Authenticator.')
        offset += attribute_length
    if code == DISCONNECT_NAK:
        raise RadiusCoAError('The router rejected the Disconnect-Message.')
    if code != DISCONNECT_ACK:
        raise RadiusCoAError('The router returned an unexpected RADIUS response.')


def disconnect_session(router, session, timeout=2.0):
    packet, request_authenticator = build_disconnect_request(router, session)
    address = str(ipaddress.IPv4Address(router.radius_vpn_address))
    secret = router.radius_shared_secret.encode('utf-8')
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(timeout)
            for attempt in range(2):
                client.sendto(packet, (address, COA_PORT))
                try:
                    response, source = client.recvfrom(MAX_PACKET_SIZE)
                except socket.timeout:
                    if attempt == 1:
                        raise
                    continue
                break
    except OSError as exc:
        raise RadiusCoAError('Could not send a RADIUS Disconnect-Message to the router.') from exc

    if source != (address, COA_PORT):
        raise RadiusCoAError('The RADIUS response came from an unexpected router address.')
    _validate_response(response, packet[1], request_authenticator, secret)
    return True
