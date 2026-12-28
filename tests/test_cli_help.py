"""Offline help checks for runtime and checkout-only CLI modules."""
import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]


def normalized_help(text, module):
    """Ignore only argparse's generated usage program name and wrapping."""
    usage, separator, body = text.partition('\n\n')
    if not separator:
        raise ValueError('Missing help body')
    usage = ' '.join(usage.split())
    for prefix in (f'usage: python -m trailcam_smtp_bridge.{module}', f'usage: {module}.py'):
        if usage == prefix or usage.startswith(prefix + ' '):
            return usage[len(prefix):].strip(), body
    raise ValueError(f'Unexpected usage prefix for {module}')


class ToolHelpTests(unittest.TestCase):
    def runtime_help(self, module, *args):
        env = dict(os.environ, COLUMNS='100', PYTHONPATH=str(ROOT / 'src'),
                   PYTHONDONTWRITEBYTECODE='1')
        result = subprocess.run(
            [sys.executable, '-m', f'trailcam_smtp_bridge.{module}', *args, '--help'],
            cwd=ROOT, env=env, capture_output=True, text=True, check=True, timeout=15)
        self.assertEqual(result.stderr, '')
        return result.stdout

    def test_checkout_queue_smtp_size_default(self):
        help_text = self.runtime_help('queue_smtp')
        self.assertIn('(default 10485760 bytes, 10 MiB)', ' '.join(help_text.split()))

    def test_tool_module_help(self):
        env = dict(os.environ, COLUMNS='100', PYTHONDONTWRITEBYTECODE='1')
        env.pop('PYTHONPATH', None)
        for tool, option in (('probe', '--live'), ('cloud_probe', '--watch'), ('smtp_probe', '--send')):
            with self.subTest(tool=tool):
                result = subprocess.run(
                    [sys.executable, '-m', f'tools.{tool}', '--help'], cwd=ROOT,
                    env=env, capture_output=True, text=True, check=True, timeout=15)
                self.assertEqual(result.stderr, '')
                self.assertTrue(result.stdout.startswith('usage: '))
                self.assertIn('--help', result.stdout)
                self.assertIn(option, result.stdout)

    def test_service_and_devices_help(self):
        service = self.runtime_help('trailcam_service')
        self.assertIn('--config', service)
        self.assertIn('--queue-db', service)
        for command, module, options in (
            ('devices', 'devices', ('--provider', '--secrets-file', '--toml', '--tz', '--check-modes')),
            ('video-jpeg', 'video_delivery', ('--clip', '--max-panels', '--separator-px',
                                              '--target-mime-bytes')),
        ):
            with self.subTest(command=command):
                self.assertIn(f'{command} --help', service)
                delegated = self.runtime_help('trailcam_service', command)
                direct = self.runtime_help(module)
                for option in options:
                    self.assertIn(option, delegated)
                self.assertEqual(normalized_help(delegated, 'trailcam_service'),
                                 normalized_help(direct, module))


if __name__ == '__main__':
    unittest.main()
