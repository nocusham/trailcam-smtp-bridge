"""Real-SIGINT abort test in an isolated child process without external connections."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / 'tests' / 'check_modes_sigint_driver.py'


class SigintChildProcessTests(unittest.TestCase):
    def test_sigint_during_reader_open_aborts_before_list_and_output(self):
        env = dict(os.environ)
        env['PYTHONPATH'] = f'{ROOT / "src"}{os.pathsep}{ROOT}'
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        result = subprocess.run(
            [sys.executable, '-B', str(DRIVER)],
            cwd=ROOT, env=env, capture_output=True, text=True,
            timeout=120, stdin=subprocess.DEVNULL,
        )
        line = next((l for l in result.stdout.splitlines() if l.startswith('RESULT ')), None)
        self.assertIsNotNone(line, f'stdout={result.stdout!r} stderr={result.stderr!r}')
        data = json.loads(line[len('RESULT '):])
        self.assertEqual(result.returncode, 130,
                         f'stdout={result.stdout!r} stderr={result.stderr!r}')
        self.assertEqual(data['code'], 130)
        self.assertEqual(data['markers'], ['sigint-at-first-control'])
        self.assertEqual(data['controls'], [960],
                         'no inventory request may follow the abort')
        self.assertEqual(data['closed'], 1, 'the local socket must be released')
        self.assertNotIn('[[cameras]]', result.stdout)
        self.assertIn('interrupted during camera inspection', result.stderr)


if __name__ == '__main__':
    unittest.main()
