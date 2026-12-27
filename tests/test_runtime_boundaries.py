"""Regression checks for moving pure diagnostic entrypoints out of runtime."""
import ast
from pathlib import Path
import unittest
from unittest.mock import patch

from trailcam_smtp_bridge.smtp_settings import read_smtp_settings


class RuntimeBoundaryTests(unittest.TestCase):
    def test_no_runtime_imports_of_pure_diagnostic_entrypoints(self):
        root = Path(__file__).resolve().parents[1]
        tools = {'probe', 'cloud_probe', 'smtp_probe'}
        unexpected = []
        for path in sorted((root / 'src' / 'trailcam_smtp_bridge').rglob('*.py')):
            if path.stem in tools:
                continue
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or '']
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    continue
                if any(name.split('.')[0] in tools | {'tools', 'archive', 'research'} for name in names):
                    unexpected.append(f'{path.name}:{node.lineno}')
        self.assertEqual(unexpected, [])

    def test_no_active_code_imports_archive(self):
        root = Path(__file__).resolve().parents[1]
        files = sorted(root.glob('*.py'))
        for directory in ('src', 'tools', 'tests', 'deploy'):
            files.extend(sorted((root / directory).rglob('*.py')))
        unexpected = []
        for path in files:
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or '']
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    continue
                if any(name.split('.')[0] in {'archive', 'research'} for name in names):
                    unexpected.append(f'{path.relative_to(root).as_posix()}:{node.lineno}')
        self.assertEqual(unexpected, [])

    def test_probe_modules_resolve_under_tools(self):
        import importlib

        tools = Path(__file__).resolve().parents[1] / 'tools'
        for name in ('probe', 'cloud_probe', 'smtp_probe'):
            with self.subTest(name=name):
                tool = importlib.import_module(f'tools.{name}')
                self.assertEqual(Path(tool.__file__).resolve(), tools / f'{name}.py')

    def test_smtp_probe_reexports_shared_settings_reader(self):
        from tools import smtp_probe

        self.assertIs(smtp_probe.read_smtp_settings, read_smtp_settings)

    def test_shared_settings_defaults_and_password_prompt(self):
        values = {'SMTP_HOST': 'example.invalid', 'SMTP_FROM': 'from@example.invalid',
                  'SMTP_TO': 'to@example.invalid', 'SMTP_USERNAME': 'fixture'}
        with patch('trailcam_smtp_bridge.smtp_settings.read_secret_values', return_value=values), \
                patch('trailcam_smtp_bridge.smtp_settings.getpass.getpass', return_value='fixture-password') as prompt:
            self.assertEqual(read_smtp_settings(),
                             ('from@example.invalid', 'to@example.invalid',
                              'example.invalid', 587, 'starttls',
                              'fixture', 'fixture-password', False))
            prompt.assert_called_once_with('SMTP password: ')

    def test_shared_settings_unencrypted_auth_is_explicit_and_case_insensitive(self):
        values = {'SMTP_HOST': 'smtp.example.invalid', 'SMTP_FROM': 'from@example.invalid',
                  'SMTP_TO': 'to@example.invalid', 'SMTP_SECURITY': 'none'}
        with (patch('trailcam_smtp_bridge.smtp_settings.read_secret_values', return_value=values),
              patch('trailcam_smtp_bridge.smtp_settings.getpass.getpass') as prompt, patch('builtins.print') as emit):
            for flag in (None, '', 'false', 'FaLsE'):
                with self.subTest(flag=flag):
                    if flag is not None:
                        values['SMTP_ALLOW_INSECURE_AUTH'] = flag
                    self.assertEqual(read_smtp_settings()[3:], (25, 'none', None, None, False))
                    with patch.dict(values, SMTP_USERNAME='fixture'), self.assertRaisesRegex(ValueError, 'allow_insecure_auth'):
                        read_smtp_settings()
            values.update(SMTP_USERNAME='fixture', SMTP_PASSWORD='REPLACE_WITH_PASSWORD')
            for flag in ('true', 'TRUE', 'tRuE'):
                values['SMTP_ALLOW_INSECURE_AUTH'] = flag
                self.assertEqual(read_smtp_settings()[3:], (25, 'none', 'fixture', values['SMTP_PASSWORD'], True))
                self.assertIn('Unencrypted authentication', emit.call_args.args[0])
            prompt.assert_not_called()
            for value in ('fixture', 'example.invalid', 'REPLACE_WITH_PASSWORD'):
                self.assertNotIn(value, str(emit.call_args_list))

    def test_invalid_manual_opt_in_fails_before_password_prompt(self):
        values = {'SMTP_HOST': 'smtp.example.invalid', 'SMTP_FROM': 'from@example.invalid',
                  'SMTP_TO': 'to@example.invalid', 'SMTP_SECURITY': 'none',
                  'SMTP_USERNAME': 'fixture', 'SMTP_ALLOW_INSECURE_AUTH': 'true'}
        with (patch('trailcam_smtp_bridge.smtp_settings.read_secret_values', return_value=values),
              patch('trailcam_smtp_bridge.smtp_settings.getpass.getpass') as prompt):
            for key, invalid in [('SMTP_SECURITY', ('starttls', 'tls')), ('SMTP_USERNAME', ('',)),
                                 ('SMTP_ALLOW_INSECURE_AUTH', ('yes', '1', '0', 'true ', ' false', 'off', True, 1))]:
                for value in invalid:
                    with self.subTest(key=key, value=value), patch.dict(values, {key: value}), \
                            self.assertRaisesRegex(ValueError, 'SMTP_ALLOW_INSECURE_AUTH'):
                        read_smtp_settings()
            prompt.assert_not_called()

    def test_shared_settings_rejects_password_without_username(self):
        values = {'SMTP_HOST': 'example.invalid', 'SMTP_FROM': 'from@example.invalid',
                  'SMTP_TO': 'to@example.invalid', 'SMTP_PASSWORD': 'fixture-password'}
        with patch('trailcam_smtp_bridge.smtp_settings.read_secret_values', return_value=values), \
                patch('trailcam_smtp_bridge.smtp_settings.getpass.getpass') as prompt:
            with self.assertRaisesRegex(ValueError, 'SMTP_USERNAME is required'):
                read_smtp_settings()
            prompt.assert_not_called()


if __name__ == '__main__':
    unittest.main()
