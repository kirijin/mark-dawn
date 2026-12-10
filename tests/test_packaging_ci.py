"""Focused packaging and installer regressions; no software is installed."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class PackagingCI(unittest.TestCase):
    def test_image_includes_djvu_tools(self):
        self.assertIn("djvulibre-bin", (ROOT / "Dockerfile").read_text())

    def test_publish_waits_for_validation_and_smoke(self):
        workflow = (ROOT / ".github/workflows/build.yml").read_text()
        for path in ("tests/**", "windows/**", "libexec/**"):
            self.assertIn(path, workflow)
        publish = workflow.split("  build-and-push:", 1)[1].split("\n  smoke:", 1)[0]
        needs = next(line for line in publish.splitlines() if line.strip().startswith("needs:"))
        for job in ("validate", "validate-windows", "smoke"):
            self.assertIn(job, needs)
        smoke = workflow.split("  smoke:", 1)[1]
        self.assertNotIn("needs: build-and-push", smoke)
        for tool in ("djvutxt", "ddjvu", "djvused"):
            self.assertIn(tool, smoke)

    def test_macos_dispatch_preserves_arguments_including_uninstall(self):
        for args in (["--langs", "eng+rus", "--data-dir", "dir with spaces", "--force"],
                     ["--install-dir", "dir with spaces", "--uninstall"]):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                bindir = base / "bin"
                bindir.mkdir()
                (bindir / "uname").write_text('#!/bin/sh\n[ "$1" = -s ] && echo Darwin || echo arm64\n')
                (bindir / "curl").write_text('#!/bin/sh\nwhile [ "$1" != -o ]; do shift; done\ncp "$DISPATCH_STUB" "$2"\n')
                (bindir / "mktemp").write_text('#!/bin/sh\nexec /usr/bin/mktemp "$HOME/install-macos.XXXXXX.sh"\n')
                for executable in bindir.iterdir():
                    executable.chmod(0o755)
                stub = base / "dispatcher"
                stub.write_text('#!/bin/bash\nprintf "%s\\0" "$@" > "$ARG_LOG"\n# ' + 'x' * 220 + '\n')
                env = dict(os.environ, HOME=tmp, PATH=f"{bindir}:/usr/bin:/bin",
                           DISPATCH_STUB=str(stub), ARG_LOG=str(base / "args"))
                result = subprocess.run(["bash", str(ROOT / "install.sh"), *args], env=env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((base / "args").read_bytes().split(b'\0')[:-1],
                                 [arg.encode() for arg in args])

    def test_apple_installer_rejects_podman_only_before_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bindir = base / "bin"
            bindir.mkdir()
            for name, body in {"sw_vers": "echo 26.0", "podman": "exit 0"}.items():
                path = bindir / name
                path.write_text(f"#!/bin/sh\n{body}\n")
                path.chmod(0o755)
            env = dict(os.environ, HOME=tmp, PATH=f"{bindir}:/usr/bin:/bin")
            result = subprocess.run(["bash", str(ROOT / "install-macos-container.sh")],
                                    env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Apple Container", result.stderr)
            self.assertFalse((base / ".local/bin/mark-dawn").exists())

    def test_apple_installer_custom_directory_and_uninstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bindir = base / "bin"
            bindir.mkdir()
            for name, body in {
                "sw_vers": "echo 26.0",
                "container": "exit 0",
                "curl": 'while [ "$1" != -o ]; do shift; done; cp "$LAUNCHER_SOURCE" "$2"',
            }.items():
                path = bindir / name
                path.write_text(f"#!/bin/sh\n{body}\n")
                path.chmod(0o755)
            env = dict(os.environ, HOME=tmp, SHELL="/bin/bash",
                       PATH=f"{bindir}:/usr/bin:/bin",
                       LAUNCHER_SOURCE=str(ROOT / "libexec/mark-dawn-container"))
            install_dir = base / "custom dir"
            data_dir = base / "data dir"
            command = ["bash", str(ROOT / "install-macos-container.sh"),
                       "--install-dir", str(install_dir)]
            result = subprocess.run(command + ["--data-dir", str(data_dir), "--langs", "fra"],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((install_dir / "mark-dawn").is_file())
            config = (base / "Library/Application Support/mark-dawn/config").read_text()
            self.assertIn(f'data_dir="{data_dir}"', config)
            self.assertIn('langs="fra"', config)
            result = subprocess.run(command + ["--uninstall"], env=env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((install_dir / "mark-dawn").exists())
            self.assertTrue(data_dir.exists())


if __name__ == "__main__":
    unittest.main()
