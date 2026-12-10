"""Focused launcher tests: isolated homes and mocked container/service commands."""
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LAUNCHERS = [ROOT / 'mark-dawn.sh', ROOT / 'libexec/mark-dawn-container', ROOT / 'libexec/mark-dawn-macos']


class LauncherSecurity(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix='mark-dawn-launcher-'))
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        for name in ('podman', 'container', 'systemctl', 'launchctl'):
            stub = self.bin / name
            stub.write_text('#!/bin/bash\nif [[ $1 == run ]]; then printf "%s\\0" "$@" > "$CAPTURE"; fi\n[[ $1 != inspect && ${2:-} != is-active ]]\n')
            stub.chmod(0o755)
        self.env = os.environ.copy()
        for name in list(self.env):
            if name.startswith('MARK_DAWN_'):
                self.env.pop(name)
        self.env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / 'config'),
                        PATH=str(self.bin) + os.pathsep + os.environ['PATH'], CAPTURE=str(self.home / 'args'))

    def run_launcher(self, launcher, *args, check=True):
        return subprocess.run(['bash', str(launcher), *map(str, args)], env=self.env,
                              text=True, capture_output=True, check=check)

    def config_path(self, launcher):
        if launcher.name == 'mark-dawn.sh':
            return self.home / 'config/mark-dawn/config'
        return self.home / 'Library/Application Support/mark-dawn/config'

    def test_literal_config_and_roundtrip_no_execution(self):
        marker = self.home / 'injected'
        literal = f'folder with spaces $(touch {marker}) "quoted" \\ backtick `touch {marker}`'
        for launcher in LAUNCHERS:
            with self.subTest(launcher=launcher.name):
                config = self.config_path(launcher)
                config.parent.mkdir(parents=True, exist_ok=True)
                config.write_text('data_dir="legacy folder with spaces"\nlangs="eng+rus"\nruntime="podman"\n')
                self.assertIn('legacy folder with spaces', self.run_launcher(launcher, 'config', 'show').stdout)
                self.run_launcher(launcher, 'config', 'set', '--data-dir', literal)
                self.assertNotIn('$(touch', config.read_text())
                subprocess.run(['bash', '-c', '. "$1"', 'bash', str(config)], check=True)
                self.assertFalse(marker.exists())
                self.run_launcher(launcher, 'config', 'set', '--langs', 'eng+rus')
                output = self.run_launcher(launcher, 'config', 'show').stdout
                self.assertIn(literal, output)
                self.assertFalse(marker.exists())
                config.write_text(f'data_dir="$(touch {marker})"\n')
                self.run_launcher(launcher, 'config', 'show')
                self.assertFalse(marker.exists())

    def test_container_arguments_preserve_spaces(self):
        data = self.home / 'data with spaces'
        for launcher in LAUNCHERS[:2]:
            with self.subTest(launcher=launcher.name):
                self.run_launcher(launcher, 'config', 'set', '--data-dir', data)
                self.run_launcher(launcher, 'start')
                args = (self.home / 'args').read_bytes().split(b'\0')
                suffix = ':Z' if launcher.name == 'mark-dawn.sh' else ''
                self.assertIn(f'{data}/Inbox:/data/Inbox{suffix}'.encode(), args)

    def test_convert_arguments_and_environment_override(self):
        data = self.home / 'data with spaces'
        self.env['MARK_DAWN_DATA_DIR'] = str(data)
        document = self.home / 'source with spaces' / 'a b.pdf'
        document.parent.mkdir()
        document.write_bytes(b'pdf')
        for launcher in LAUNCHERS[:2]:
            with self.subTest(launcher=launcher.name):
                self.run_launcher(launcher, 'convert', document, '--docx')
                args = (self.home / 'args').read_bytes().split(b'\0')
                suffix = ':Z' if launcher.name == 'mark-dawn.sh' else ''
                self.assertIn(f'{data}/Inbox:/data/Inbox{suffix}'.encode(), args)
                self.assertIn(f'{document.parent.resolve()}:/input{suffix}'.encode(), args)
                self.assertIn(b'/input/a b.pdf', args)
                self.assertIn(b'--docx', args)

    def test_service_files_escape_and_keep_spaces(self):
        data = self.home / 'data & spaces'
        for launcher in LAUNCHERS:
            with self.subTest(launcher=launcher.name):
                self.run_launcher(launcher, 'config', 'set', '--data-dir', data)
                self.run_launcher(launcher, 'install-systemd' if launcher.name == 'mark-dawn.sh' else 'install-service')
                if launcher.name == 'mark-dawn.sh':
                    unit = (self.home / '.config/systemd/user/mark-dawn.service').read_text()
                    self.assertIn(f'"{data}/Inbox:/data/Inbox:Z"', unit)
                else:
                    plist = plistlib.loads((self.home / 'Library/LaunchAgents/com.mark-dawn.watcher.plist').read_bytes())
                    self.assertIn(str(data) + '/Inbox', str(plist))

    def test_optional_env_forwarded_to_container(self):
        self.env['MARK_DAWN_WORKERS'] = '3'
        self.env['MARK_DAWN_KEEP_RAW'] = '1'
        for launcher in LAUNCHERS[:2]:
            with self.subTest(launcher=launcher.name):
                self.run_launcher(launcher, 'start')
                args = (self.home / 'args').read_bytes().split(b'\0')
                self.assertIn(b'MARK_DAWN_WORKERS=3', args)
                self.assertIn(b'MARK_DAWN_KEEP_RAW=1', args)


if __name__ == '__main__':
    unittest.main()
