"""Real-SIGINT abort tests in isolated child processes without external connections.

Each scenario runs the real CLI entry point with real readers and synthetic
in-memory peers, sends exactly one real SIGINT at a selectable signal point
and records the control commands the peer observed, the close count, the
actual trailcam_service.main return value and the process exit code.
Application output (stdout/stderr) is captured separately from the technical
result file.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / 'tests' / 'check_modes_sigint_driver.py'

SCENARIOS = (
    # scenario, control codes observed at end, exit code, regular output expected
    ('ubox-first-control', [960], 130, False),
    ('ucon-stop-live', [960, 8474, 0], 130, False),
    ('ubox-stop-live', [960, 0], 130, False),
    ('ubox-logout', [960, 0, 256, 960], 130, False),
    ('ubox-socket-close', [960, 0, 256, 960], 130, False),
    ('ucon-logout', [960, 8474, 0, 256, 960], 130, False),
    ('ubox-none', [960, 0, 256, 960], 0, True),
    ('ucon-none', [960, 8474, 0, 256, 960], 0, True),
)


class SigintChildProcessTests(unittest.TestCase):
    maxDiff = None

    def run_scenario(self, scenario):
        env = dict(os.environ)
        env['PYTHONPATH'] = f'{ROOT / "src"}{os.pathsep}{ROOT}'
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        with tempfile.TemporaryDirectory() as tmp:
            result_path = Path(tmp) / 'result.json'
            result = subprocess.run(
                [sys.executable, '-B', str(DRIVER), scenario, str(result_path)],
                cwd=ROOT, env=env, capture_output=True, text=True,
                timeout=120, stdin=subprocess.DEVNULL,
            )
            data = (json.loads(result_path.read_text(encoding='utf-8'))
                    if result_path.exists() else None)
        return result, data

    def test_signal_points(self):
        for scenario, codes, code, expect_output in SCENARIOS:
            with self.subTest(scenario=scenario):
                result, data = self.run_scenario(scenario)
                context = f'stdout={result.stdout!r} stderr={result.stderr!r}'
                self.assertIsNotNone(data, context)
                self.assertEqual(result.returncode, code, context)
                self.assertEqual(data['code'], code, context)
                self.assertEqual(data['controls'], codes, context)
                self.assertEqual(data['closed'], 1,
                                 'the local socket must be closed exactly once')
                if code == 130:
                    self.assertTrue(data['markers'], 'a real SIGINT must have been sent')
                    self.assertNotIn('[[cameras]]', result.stdout, context)
                    self.assertNotIn('account cameras', result.stdout, context)
                    self.assertIn('interrupted during camera inspection',
                                  result.stderr, context)
                else:
                    self.assertEqual(data['markers'], [])
                    self.assertIn('[[cameras]]', result.stdout, context)


if __name__ == '__main__':
    unittest.main()
