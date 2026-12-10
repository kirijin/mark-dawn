#!/usr/bin/env python3
"""Isolated regressions for incomplete PDF, DjVu and OCR conversions."""
import os
import importlib.util
import hashlib
import tempfile
import unittest
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_sandbox = tempfile.TemporaryDirectory()
_spec = importlib.util.spec_from_file_location(
    "conversion_safety_converter", Path(__file__).resolve().parent.parent / "convert_pdf.py")
assert _spec is not None and _spec.loader is not None
converter = importlib.util.module_from_spec(_spec)
with mock.patch.dict(os.environ, {
    "MARK_DAWN_OUT_DIR": str(Path(_sandbox.name) / "out"),
    "MARK_DAWN_FAILED_DIR": str(Path(_sandbox.name) / "failed"),
    "MARK_DAWN_MAX_PAGES": "50",
}):
    _spec.loader.exec_module(converter)


class ConversionSafety(unittest.TestCase):
    def setUp(self):
        self.out = Path(_sandbox.name) / (self.id().rsplit('.', 1)[-1] + '.md')
        self.source = Path('input.pdf')

    def test_pdf_page_limit_rejects_digital_and_scanned_before_conversion(self):
        for avg in (0, 200):
            with self.subTest(avg=avg), \
                 mock.patch.object(converter, '_pdf_text_ratio', return_value=(avg, 51)), \
                 mock.patch.object(converter, '_pdf_markdown') as extract, \
                 mock.patch.object(converter.fitz, 'open') as render:
                with self.assertRaisesRegex(ValueError, 'limit'):
                    converter._handle_pdf(self.source, self.out)
                extract.assert_not_called()
                render.assert_not_called()
                self.assertFalse(self.out.exists())

    def test_page_limit_rejects_before_pdf_text_scan(self):
        doc = mock.MagicMock()
        doc.__len__.return_value = 51
        with mock.patch.object(converter.fitz, 'open', return_value=doc):
            with self.assertRaisesRegex(ValueError, 'limit'):
                converter._pdf_text_ratio(self.source)
        doc.__iter__.assert_not_called()
        doc.close.assert_called_once()

    def test_djvu_limit_and_unknown_count_reject_before_extraction(self):
        for pages in (0, 51):
            with self.subTest(pages=pages), \
                 mock.patch.object(converter, '_djvu_page_count', return_value=pages), \
                 mock.patch.object(converter.subprocess, 'run') as run:
                with self.assertRaises(ValueError):
                    converter._handle_djvu(Path('input.djvu'), self.out)
                run.assert_not_called()
                self.assertFalse(self.out.exists())

    def test_ocr_exception_fails_even_after_successful_page(self):
        engine = mock.Mock(side_effect=[SimpleNamespace(txts=['text'], boxes=None), RuntimeError('broken')])
        with mock.patch.object(converter, '_make_rapidocr_engine', return_value=engine), \
             mock.patch.object(converter, 'DESKEW', False):
            with self.assertRaisesRegex(RuntimeError, 'page 2'):
                converter._ocr_with_rapidocr([object(), object()], self.out)
        self.assertFalse(self.out.exists())

    def test_blank_ocr_pages_allowed_with_other_text(self):
        engine = mock.Mock(side_effect=[SimpleNamespace(txts=[], boxes=None),
                                        SimpleNamespace(txts=['text'], boxes=None)])
        with mock.patch.object(converter, '_make_rapidocr_engine', return_value=engine), \
             mock.patch.object(converter, 'DESKEW', False):
            converter._ocr_with_rapidocr([object(), object()], self.out)
        self.assertIn('text', self.out.read_text())

    def test_empty_aggregate_fails_and_preserves_existing_output(self):
        self.out.write_text('existing')
        with self.assertRaisesRegex(ValueError, 'no text'):
            converter._atomic_write(self.out, ' \n', ocr=True)
        self.assertEqual(self.out.read_text(), 'existing')

    def test_empty_digital_pdf_fails(self):
        with mock.patch.object(converter, '_pdf_text_ratio', return_value=(200, 1)), \
             mock.patch.object(converter, '_pdf_markdown', return_value='  '):
            with self.assertRaisesRegex(ValueError, 'no text'):
                converter._handle_pdf(self.source, self.out)
        self.assertFalse(self.out.exists())


    def test_snapshot_refuses_symlink(self):
        target = Path(_sandbox.name) / 'outside.bin'
        target.write_bytes(b'outside content')
        link = Path(_sandbox.name) / 'input.pdf'
        link.symlink_to(target)
        snapshot = Path(_sandbox.name) / 'symlink-refused.snap'
        with self.assertRaisesRegex(ValueError, 'symlink'):
            converter._snapshot_input(link, snapshot, 10**9)
        self.assertFalse(snapshot.exists())

    def test_snapshot_copies_regular_file(self):
        source = Path(_sandbox.name) / 'regular.pdf'
        source.write_bytes(b'PLAIN TEXT')
        snapshot = Path(_sandbox.name) / 'regular.snap'
        identity, digest = converter._snapshot_input(source, snapshot, 10**9)
        self.assertEqual(snapshot.read_bytes(), b'PLAIN TEXT')
        self.assertEqual(digest, hashlib.sha256(b'PLAIN TEXT').hexdigest())
        self.assertIn(source.stat().st_ino, identity)

    def test_missing_djvu_rendered_page_fails(self):
        native = SimpleNamespace(returncode=0, stdout='')
        with mock.patch.object(converter, '_djvu_page_count', return_value=1), \
             mock.patch.object(converter.shutil, 'which', return_value=True), \
             mock.patch.object(converter.subprocess, 'run', side_effect=[native, None]), \
             mock.patch.object(converter, '_ocr_with_rapidocr') as ocr:
            with self.assertRaisesRegex(RuntimeError, 'page 1'):
                converter._handle_djvu(Path('input.djvu'), self.out)
            ocr.assert_not_called()
        self.assertFalse(self.out.exists())


    def test_output_collision_at_publish_preserves_existing_file(self):
        source = Path(_sandbox.name) / 'race.csv'
        source.write_text('data')
        destination = converter.OUT_DIR / 'race.md'
        real_link = os.link
        def link_with_race(src, dst):
            if Path(dst) == destination:
                destination.write_text('other writer')
            return real_link(src, dst)
        handler = mock.Mock()
        handler.convert.side_effect = lambda src, out: out.write_text('converted')
        with mock.patch.object(sys, 'argv', ['convert_pdf.py', str(source)]), \
             mock.patch.object(converter, '_load_plugins'), \
             mock.patch.dict(converter.HANDLERS, {'.csv': handler}), \
             mock.patch.object(converter.os, 'link', side_effect=link_with_race):
            with self.assertRaises(SystemExit) as result:
                converter.main()
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(destination.read_text(), 'other writer')
        self.assertEqual((converter.OUT_DIR / 'race (1).md').read_text(), 'converted')

    def test_dangling_symlink_is_a_collision(self):
        path = converter.OUT_DIR / 'dangling.md'
        path.symlink_to(converter.OUT_DIR / 'missing-target')
        self.assertEqual(converter._unique_path(converter.OUT_DIR, path.name).name,
                         'dangling (1).md')


if __name__ == '__main__':
    unittest.main()
