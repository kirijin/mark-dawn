#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 kirijin <avel.ronin@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Drift guard for the per-platform launchers.

The three launchers (Linux container, macOS Apple Container, macOS
brew/venv) are deliberately self-contained single files — `curl | bash`
installs one file and every installer stages it verbatim — so the config
parsing plumbing is duplicated per platform. That duplication is only safe
while the copies stay byte-identical: a fix applied to one launcher silently
misses the others (this class produced the MARK_DAWN_STATE_FILE drift).

This test extracts the shared function bodies, normalizes whitespace, and
fails when any copy drifts. When it fails: apply the same edit to ALL THREE
files listed in LAUNCHERS, not just the one you are working on.
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAUNCHERS = [
    ROOT / "mark-dawn.sh",
    ROOT / "libexec" / "mark-dawn-container",
    ROOT / "libexec" / "mark-dawn-macos",
]

# Function bodies that must stay identical in every launcher.
SHARED_FUNCTIONS = [
    "parse_legacy_value",
    "read_config",
    "write_config_value",
    "ensure_dirs",
]


def extract_function(path: Path, name: str) -> str | None:
    """Return the body of name() as normalized text, or None if absent."""
    text = path.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\(\) \{{\n(.*?^\}})$", text, re.S | re.M)
    if match is None:
        return None
    lines = (li.strip() for li in match.group(1).splitlines())
    return "\n".join(li for li in lines if li)


class LauncherParity(unittest.TestCase):
    def test_shared_functions_identical_across_launchers(self):
        for name in SHARED_FUNCTIONS:
            with self.subTest(function=name):
                bodies = {}
                for launcher in LAUNCHERS:
                    bodies[launcher.name] = extract_function(launcher, name)
                missing = [n for n, b in bodies.items() if b is None]
                self.assertFalse(
                    missing,
                    f"{name}() not found in {missing} — the parity guard "
                    "tracks the three canonical launchers; update "
                    "LAUNCHERS/SHARED_FUNCTIONS if the layout changed",
                )
                unique = {b for b in bodies.values()}
                self.assertEqual(
                    len(unique), 1,
                    f"{name}() drifted between launchers: "
                    + ", ".join(sorted(bodies))
                    + " — apply the same change to all three launchers",
                )


if __name__ == "__main__":
    unittest.main()
