"""Child-process driver for the real-SIGINT inspection abort test.

Not collected by unittest discovery. Runs the real CLI entry point with a
synthetic UBox peer and sends SIGINT to its own process when the first
reader control command arrives. Prints one RESULT json line for the parent.
"""
import json
import os
import signal
import sys
import tempfile
from ipaddress import IPv4Address
from pathlib import Path
from unittest.mock import AsyncMock, patch

from trailcam_smtp_bridge import trailcam_service
from trailcam_smtp_bridge.camera import p4p_relay, ubox_relay

from tests.test_dl04_relay import CONV, Clock, access_body
from tests.test_ubox_relay import FIRST, SECOND, ClipRelay

UID = 'SYNTHETIC-SIGINT-1'
PASSWORD = 'SyntheticRelay1'


def fake_relay_credentials(device):
    return device['device_uid'], PASSWORD, ''


def main():
    clock = Clock()
    peer = ClipRelay(clock)
    peer.access_reply = access_body(0)
    markers = []
    original_respond = peer.respond

    def respond(messages):
        if peer.controls and not markers:
            markers.append('sigint-at-first-control')
            os.kill(os.getpid(), signal.SIGINT)
        return original_respond(messages)

    peer.respond = respond
    infos = [{'device_uid': UID, 'device_name': 'Synthetic SIGINT camera'}]
    with tempfile.TemporaryDirectory() as tmp:
        secrets = Path(tmp) / 'ubox.env'
        secrets.write_text(
            'UBOX_ACCOUNT=synthetic@example.invalid\nUBOX_PASSWORD=SyntheticPass1!\n',
            encoding='utf-8')
        secrets.chmod(0o600)
        with patch('trailcam_smtp_bridge.devices.fetch_devices',
                   new=AsyncMock(return_value=infos)), \
             patch('trailcam_smtp_bridge.camera_selection.relay_credentials',
                   side_effect=fake_relay_credentials), \
             patch.object(ubox_relay, 'socket', return_value=peer), \
             patch.object(ubox_relay, 'monotonic', clock), \
             patch.object(ubox_relay.secrets, 'token_bytes', return_value=CONV), \
             patch.object(IPv4Address, 'is_global', True), \
             patch.object(p4p_relay, 'discover_relay_endpoints',
                          new=AsyncMock(return_value=(FIRST, SECOND))):
            code = trailcam_service.main([
                'devices', '--provider', 'ubox', '--secrets-file', str(secrets),
                '--check-modes', '--toml',
            ])
    result = {
        'code': code,
        'controls': [int.from_bytes(c[12:16], 'little') for c in peer.controls],
        'closed': peer.closed,
        'markers': markers,
    }
    sys.stdout.write('RESULT ' + json.dumps(result) + '\n')
    sys.stdout.flush()
    return code


if __name__ == '__main__':
    raise SystemExit(main())
