"""Child-process driver for the real-SIGINT inspection abort tests.

Not collected by unittest discovery. Runs the real CLI entry point with a
synthetic peer and sends at most one real SIGINT to its own process at a
selectable signal point. Application output stays on stdout/stderr; the
technical result is written to the separate result file named in argv.

Usage: check_modes_sigint_driver.py <provider>-<point> <result-file>
Points: first-control, stop-live, logout, socket-close, none.
"""
import json
import os
import signal
import sys
import tempfile
from ipaddress import IPv4Address
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from trailcam_smtp_bridge import trailcam_service
from trailcam_smtp_bridge.camera import _p4p as wire
from trailcam_smtp_bridge.camera import dl04_relay, p4p_relay, ubox_relay

from tests.test_dl04_relay import ADDRESS, CONV, Clock, access_body
from tests.test_dl04_sd import ListRelay, T
from tests.test_ubox_relay import FIRST, SECOND, ClipRelay

NOW = T + 100
PASSWORD = 'SyntheticRelay1'
LOGOUT_COMMAND = 0x00241207
STOP_LIVE_KIND = 1


def fake_relay_credentials(device):
    return device['device_uid'], PASSWORD, ''


def control_kind(control):
    return int.from_bytes(control[0:4], 'little')


def control_code(control):
    return int.from_bytes(control[12:16], 'little')


def main():
    scenario = sys.argv[1]
    result_path = Path(sys.argv[2])
    provider, _, point = scenario.partition('-')
    clock = Clock()
    if provider == 'ubox':
        peer = ClipRelay(clock)
        peer.access_reply = access_body(0)
        reader_module = ubox_relay
        discovery = patch.object(p4p_relay, 'discover_relay_endpoints',
                                 new=AsyncMock(return_value=(FIRST, SECOND)))
    else:
        peer = ListRelay(clock)
        peer.access_reply = access_body(1)
        reader_module = dl04_relay
        discovery = patch('trailcam_smtp_bridge.camera.dl04_discovery.discover_relays',
                          new=AsyncMock(return_value=((ADDRESS, 20001),)))
    markers = []
    uid = 'SYNTHETIC-SIGINT-1'

    def fire(name):
        if not markers:
            markers.append(name)
            os.kill(os.getpid(), signal.SIGINT)

    original_respond = peer.respond
    original_send = peer.send
    original_close = peer.close

    def respond(messages):
        if point == 'first-control' and peer.controls:
            fire('first-control')
        elif (point == 'stop-live' and peer.controls
              and control_kind(peer.controls[-1]) == STOP_LIVE_KIND):
            fire('stop-live')
        return original_respond(messages)

    def send(packet):
        if point == 'logout':
            plain = wire.decode(packet)
            if plain is not None and wire.command(plain) == LOGOUT_COMMAND:
                fire('logout')
        return original_send(packet)

    def close():
        if point == 'socket-close':
            fire('socket-close')
        return original_close()

    peer.respond = respond
    peer.send = send
    peer.close = close
    infos = [{'device_uid': uid, 'device_name': 'Synthetic SIGINT camera'}]
    with tempfile.TemporaryDirectory() as tmp:
        secrets = Path(tmp) / f'{provider}.env'
        secrets.write_text(
            f'{provider.upper()}_ACCOUNT=synthetic@example.invalid\n'
            f'{provider.upper()}_PASSWORD=SyntheticPass1!\n',
            encoding='utf-8')
        secrets.chmod(0o600)
        with patch('trailcam_smtp_bridge.devices.fetch_devices',
                   new=AsyncMock(return_value=infos)), \
             patch('trailcam_smtp_bridge.camera_selection.relay_credentials',
                   side_effect=fake_relay_credentials), \
             patch.object(reader_module, 'socket', return_value=peer), \
             patch.object(reader_module, 'monotonic', clock), \
             patch.object(reader_module.secrets, 'token_bytes', return_value=CONV), \
             patch.object(IPv4Address, 'is_global', True), \
             patch('trailcam_smtp_bridge.devices.time',
                   SimpleNamespace(time=lambda: NOW, monotonic=clock)), \
             discovery:
            code = trailcam_service.main([
                'devices', '--provider', provider, '--secrets-file', str(secrets),
                '--check-modes', '--toml',
            ])
    result = {
        'scenario': scenario,
        'code': code,
        'controls': [control_code(c) for c in peer.controls],
        'closed': peer.closed,
        'markers': markers,
    }
    result_path.write_text(json.dumps(result), encoding='utf-8')
    return code


if __name__ == '__main__':
    raise SystemExit(main())
