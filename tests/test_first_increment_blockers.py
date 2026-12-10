"""Isolated regressions for publication and queued inbox path safety."""
import importlib.util
import contextlib
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load(name, file, modules):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


class FirstIncrementBlockers(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.inbox = self.root / 'inbox'
        self.out = self.root / 'out'
        self.inbox.mkdir()
        self.out.mkdir()
        self.source = self.inbox / 'input.csv'
        self.source.write_text('original')
        pil = types.ModuleType('PIL')
        pil.Image = mock.Mock()
        with mock.patch.dict(os.environ, {'MARK_DAWN_OUT_DIR': str(self.out),
                                         'MARK_DAWN_FAILED_DIR': str(self.root / 'failed')}):
            self.converter = load('isolated_converter', 'convert_pdf.py', {
                'fitz': mock.Mock(), 'pymupdf4llm': mock.Mock(), 'PIL': pil,
                'docx_styler': mock.Mock(), 'cv2': None, 'numpy': None,
                'rapidocr': None,
            })
        observers = types.ModuleType('watchdog.observers')
        observers.Observer = object
        events = types.ModuleType('watchdog.events')
        events.FileSystemEventHandler = object
        self.watcher = load('isolated_watcher', 'watcher.py', {
            'watchdog': types.ModuleType('watchdog'),
            'watchdog.observers': observers, 'watchdog.events': events,
        })
        self.watcher.INBOX = self.inbox
        self.watcher.INBOX_ROOT = str(self.inbox.resolve())
        self.watcher.RESEARCH = self.out
        self.watcher.STATE_FILE = None
        self.watcher._pending = {}

    def test_converter_does_not_publish_when_source_changes(self):
        c = self.converter
        seen = []
        def convert(args, **kwargs):
            src = Path(args[1])
            seen.append((src.name, src.read_text()))
            self.source.write_text('modified')
            return types.SimpleNamespace(returncode=0, stdout='stale output')
        with mock.patch.object(sys, 'argv', ['convert_pdf.py', str(self.source)]), \
             mock.patch.object(c, '_load_plugins'), \
             mock.patch.object(c.subprocess, 'run', side_effect=convert):
            with self.assertRaises(SystemExit) as result:
                c.main()
        self.assertNotEqual(result.exception.code, 0)
        self.assertEqual(seen, [('input.csv', 'original')])
        self.assertEqual(self.source.read_text(), 'modified')
        self.assertEqual(list(self.out.glob('*.md')), [])

    def test_converter_publishes_stable_source(self):
        c = self.converter
        def convert(args, **kwargs):
            self.assertEqual(Path(args[1]).name, self.source.name)
            return types.SimpleNamespace(returncode=0, stdout=Path(args[1]).read_text())
        with mock.patch.object(sys, 'argv', ['convert_pdf.py', str(self.source)]), \
             mock.patch.object(c, '_load_plugins'), \
             mock.patch.object(c.subprocess, 'run', side_effect=convert):
            with self.assertRaises(SystemExit) as result:
                c.main()
        self.assertEqual(result.exception.code, 0)
        self.assertIn('original', (self.out / 'input.md').read_text())
        self.assertEqual(self.source.read_text(), 'original')

    def test_replaced_source_is_not_published_even_if_content_matches(self):
        c = self.converter
        def convert(args, **kwargs):
            self.source.rename(self.root / 'retained.csv')
            self.source.write_text('original')
            return types.SimpleNamespace(returncode=0, stdout='stale output')
        with mock.patch.object(sys, 'argv', ['convert_pdf.py', str(self.source)]), \
             mock.patch.object(c, '_load_plugins'), \
             mock.patch.object(c.subprocess, 'run', side_effect=convert):
            with self.assertRaises(SystemExit) as result:
                c.main()
        self.assertNotEqual(result.exception.code, 0)
        self.assertEqual(list(self.out.glob('*.md')), [])
        self.assertEqual((self.root / 'retained.csv').read_text(), 'original')
        self.assertEqual(self.source.read_text(), 'original')

    def test_queued_file_or_parent_symlink_is_rejected(self):
        w = self.watcher
        outside = self.root / 'outside'
        outside.mkdir()
        target = outside / 'input.csv'
        target.write_text('private')
        for kind in ('file', 'parent'):
            with self.subTest(kind=kind):
                directory = self.inbox / kind
                directory.mkdir()
                path = directory / 'input.csv'
                path.write_text('safe')
                w._touch(path)
                self.assertIn(path, w._pending)
                retained = self.root / (kind + '-retained')
                if kind == 'file':
                    path.rename(retained)
                    path.symlink_to(target)
                else:
                    directory.rename(retained)
                    directory.symlink_to(outside, target_is_directory=True)
                w._pending[path]['ready_at'] = 0
                with mock.patch.object(w, '_stable_size', return_value=True), \
                     mock.patch.object(w, '_convert') as convert:
                    w._process_pending(9999999999)
                    convert.assert_not_called()
                self.assertEqual(target.read_text(), 'private')
                self.assertTrue(retained.exists())
                w._pending.clear()

    def test_symlinks_within_inbox_are_also_rejected(self):
        w = self.watcher
        file_link = self.inbox / 'link.csv'
        file_link.symlink_to(self.source)
        parent_link = self.inbox / 'alias'
        parent_link.symlink_to(self.inbox, target_is_directory=True)
        for path in (file_link, parent_link / self.source.name):
            with self.subTest(path=path):
                w._touch(path)
                self.assertNotIn(path, w._pending)
                with mock.patch.object(w, '_convert') as convert:
                    self.assertFalse(w.process_file(path))
                    convert.assert_not_called()
        self.assertEqual(self.source.read_text(), 'original')


if __name__ == '__main__':
    unittest.main()
