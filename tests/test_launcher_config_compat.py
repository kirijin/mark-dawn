"""Legacy launcher configuration compatibility and data-only parsing."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LAUNCHERS = (ROOT / 'mark-dawn.sh', ROOT / 'libexec/mark-dawn-container',
             ROOT / 'libexec/mark-dawn-macos')


class ConfigCompatibility(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix='mark-dawn-config-'))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('MARK_DAWN_')}
        bin_dir = self.home / 'bin'
        bin_dir.mkdir()
        podman = bin_dir / 'podman'
        podman.write_text('#!/bin/sh\nexit 0\n')
        podman.chmod(0o755)
        self.env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / 'config'),
                        PATH=str(bin_dir) + os.pathsep + os.environ['PATH'])

    def run_config(self, launcher, config, *args):
        directory = (self.home / 'config/mark-dawn' if launcher.name == 'mark-dawn.sh'
                     else self.home / 'Library/Application Support/mark-dawn')
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'config').write_text(config)
        return subprocess.run(['bash', str(launcher), 'config', *(args or ('show',))],
                              env=self.env, text=True, capture_output=True)

    def test_legacy_safe_expansion_and_quoting(self):
        cases = [
            ('"$HOME/Documents/Archive"', f'{self.home}/Documents/Archive'),
            ('"${HOME}/quoted \\"name\\" and \\\\ slash"', f'{self.home}/quoted "name" and \\ slash'),
            ("'$HOME/literal'", '$HOME/literal'),
            ('"\\$HOME/literal"', '$HOME/literal'),
            ('"$HOME_suffix/${HOME}/$OTHER"', f'$HOME_suffix/{self.home}/$OTHER'),
            ('"ordinary \\q"', 'ordinary \\q'),
        ]
        for launcher in LAUNCHERS:
            for raw, expected in cases:
                with self.subTest(launcher=launcher.name, raw=raw):
                    result = self.run_config(launcher, f'data_dir={raw}\n')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f'data_dir: {expected}\n', result.stdout)

    def test_no_expansion_or_execution_and_v2_remains_literal(self):
        marker = self.home / 'executed'
        malicious = f'$(touch {marker}) `touch {marker}` ${{HOME:-bad}} $OTHER'
        for launcher in LAUNCHERS:
            for config in (f'data_dir="{malicious}"\n',
                           '# mark-dawn config v2\ndata_dir="%24HOME/%2524HOME"\n'):
                with self.subTest(launcher=launcher.name, config=config):
                    result = self.run_config(launcher, config)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    expected = '$HOME/%24HOME' if config.startswith('#') else malicious
                    self.assertIn(f'data_dir: {expected}\n', result.stdout)
                    self.assertFalse(marker.exists())

    def test_legacy_value_migrates_to_v2_and_roundtrips(self):
        for launcher in LAUNCHERS:
            with self.subTest(launcher=launcher.name):
                result = self.run_config(launcher, 'data_dir="$HOME/a \\"quoted\\" path"\n',
                                         'set', '--langs', 'eng+rus')
                self.assertEqual(result.returncode, 0, result.stderr)
                result = subprocess.run(['bash', str(launcher), 'config', 'show'],
                                        env=self.env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'data_dir: {self.home}/a "quoted" path\n', result.stdout)

    def test_unmatched_quote_requires_explicit_migration(self):
        for launcher in LAUNCHERS:
            for raw in ('"unterminated', "'unterminated"):
                with self.subTest(launcher=launcher.name, raw=raw):
                    result = self.run_config(launcher, f'data_dir={raw}\n')
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('migrat', result.stderr.lower())


if __name__ == '__main__':
    unittest.main()
