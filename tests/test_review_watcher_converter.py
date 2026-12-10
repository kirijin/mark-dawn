"""Focused regressions for watcher and converter review findings."""
import os
import sys
import multiprocessing

from pathlib import Path
from unittest import mock

from test_first_increment_blockers import FirstIncrementBlockers


class ReviewSafety(FirstIncrementBlockers):
    def test_converter_rejects_oversize_before_hashing(self):
        c = self.converter
        with mock.patch.dict(os.environ, {'MARK_DAWN_MAX_INPUT_MB': '0'}), \
             mock.patch.object(sys, 'argv', ['convert_pdf.py', str(self.source)]), \
             mock.patch.object(c, '_load_plugins') as load:
            with self.assertRaises(SystemExit) as result:
                c.main()
        self.assertNotEqual(result.exception.code, 0)
        load.assert_not_called()
        self.assertFalse(list(self.out.glob('*.md')))

    def test_watcher_rejects_oversize_before_conversion(self):
        with mock.patch.dict(os.environ, {'MARK_DAWN_MAX_INPUT_MB': '0'}), \
             mock.patch.object(self.watcher, '_convert') as convert:
            self.assertFalse(self.watcher.process_file(self.source))
            convert.assert_not_called()

    def test_docx_dedup_requires_unchanged_both_outputs(self):
        w = self.watcher
        folder = self.inbox / '2docx'
        folder.mkdir()
        source = folder / 'input.csv'
        source.write_text('data')
        md = self.out / 'input.md'
        docx = self.out / 'input.docx'
        def convert(path):
            md.write_text('markdown')
            docx.write_bytes(b'docx')
            return md
        with mock.patch.object(w, '_convert', side_effect=convert) as run, \
             mock.patch.object(w, '_quality_report', return_value=0):
            self.assertTrue(w.process_file(source))
            self.assertTrue(w.process_file(source))
            self.assertEqual(run.call_count, 1)
            docx.write_bytes(b'changed')
            self.assertTrue(w.process_file(source))
            self.assertEqual(run.call_count, 2)
            docx.unlink()
            self.assertTrue(w.process_file(source))
            self.assertEqual(run.call_count, 3)

    def test_docx_existing_file_never_overwritten(self):
        c = self.converter
        (self.out / 'input.docx').write_bytes(b'existing')
        handler = mock.Mock()
        handler.convert.side_effect = lambda src, out: out.write_text('markdown')
        def make_docx(md):
            md.with_suffix('.docx').write_bytes(b'new docx')
        with mock.patch.object(sys, 'argv', ['convert_pdf.py', str(self.source), '--docx']), \
             mock.patch.object(c, '_load_plugins'), \
             mock.patch.dict(c.HANDLERS, {'.csv': handler}), \
             mock.patch.object(c, '_md_to_docx', side_effect=make_docx):
            with self.assertRaises(SystemExit) as result:
                c.main()
        self.assertEqual(result.exception.code, 0)
        self.assertEqual((self.out / 'input.docx').read_bytes(), b'existing')
        self.assertEqual((self.out / 'input (1).docx').read_bytes(), b'new docx')
        self.assertTrue((self.out / 'input (1).md').exists())

    def test_windows_pid_liveness_does_not_send_signal(self):
        c = self.converter
        with mock.patch.object(c.os, 'name', 'nt'), mock.patch.object(c.os, 'kill') as kill:
            self.assertTrue(c._pid_alive(1234))
            kill.assert_not_called()

    def test_old_live_lock_is_not_stolen(self):
        c = self.converter
        lock = c._lock_path(self.source)
        lock.write_text(str(os.getpid()))
        os.utime(lock, (1, 1))
        self.assertIsNone(c._acquire_lock(self.source))
        self.assertTrue(lock.exists())

    def test_status_binds_loopback(self):
        w = self.watcher
        with mock.patch.object(w.socketserver, 'ThreadingTCPServer') as server:
            w._start_status_server(12345)
        self.assertEqual(server.call_args.args[0], ('127.0.0.1', 12345))

    def test_worker_saturation_keeps_new_event(self):
        w = self.watcher
        old = {'seen': 1, 'ready_at': 1, 'attempts': 2}
        fresh = {'seen': 9, 'ready_at': 15, 'attempts': 0}
        w._pending[self.source] = fresh
        w._requeue_if_absent(self.source, old, 3)
        self.assertIs(w._pending[self.source], fresh)
        self.assertEqual(fresh['ready_at'], 15)

    def test_event_during_size_probe_keeps_debounce(self):
        w = self.watcher
        w._pending[self.source] = {'seen': 0, 'ready_at': 0, 'attempts': 0}
        def unstable(path):
            w._touch(path)
            return False
        with mock.patch.object(w, '_stable_size', side_effect=unstable), \
             mock.patch.object(w.time, 'time', return_value=100):
            w._process_pending(10)
        self.assertEqual(w._pending[self.source]['ready_at'], 100 + w.DEBOUNCE)

    def test_racing_docx_publication_does_not_overwrite(self):
        c = self.converter
        handler = mock.Mock()
        handler.convert.side_effect = lambda src, out: out.write_text('markdown')
        def make_docx(md):
            md.with_suffix('.docx').write_bytes(b'new')
        real_link = os.link
        def race(src, dst):
            if Path(dst) == self.out / 'input.docx':
                Path(dst).write_bytes(b'other writer')
            return real_link(src, dst)
        with mock.patch.object(sys, 'argv', ['convert_pdf.py', str(self.source), '--docx']), \
             mock.patch.object(c, '_load_plugins'), \
             mock.patch.dict(c.HANDLERS, {'.csv': handler}), \
             mock.patch.object(c, '_md_to_docx', side_effect=make_docx), \
             mock.patch.object(c.os, 'link', side_effect=race):
            with self.assertRaises(SystemExit) as result:
                c.main()
        self.assertNotEqual(result.exception.code, 0)
        self.assertEqual((self.out / 'input.docx').read_bytes(), b'other writer')
        self.assertEqual((self.out / 'input.md').read_text(), 'markdown')

    def test_snapshot_size_limit_detects_growth_after_initial_stat(self):
        c = self.converter
        self.source.write_bytes(b'1234')
        original_fstat = c.os.fstat
        def growth(fd):
            st = original_fstat(fd)
            with self.source.open('ab') as out:
                out.write(b'5678')
            return st
        with mock.patch.object(c.os, 'fstat', side_effect=growth):
            with self.assertRaisesRegex(ValueError, 'too large'):
                c._snapshot_input(self.source, self.root / 'snapshot', 4)


    def test_real_docx_writer_produces_readable_document(self):
        import docx_styler
        from docx import Document
        c = self.converter
        handler = mock.Mock()
        handler.convert.side_effect = lambda src, out: out.write_text('# Heading\n\nBody')
        with mock.patch.object(sys, 'argv', ['convert_pdf.py', str(self.source), '--docx']), \
             mock.patch.object(c, '_load_plugins'), \
             mock.patch.dict(c.HANDLERS, {'.csv': handler}), \
             mock.patch.dict(sys.modules, {'docx_styler': docx_styler}), \
             mock.patch.object(c, 'docx_styler', docx_styler):
            with self.assertRaises(SystemExit) as result:
                c.main()
        self.assertEqual(result.exception.code, 0)
        self.assertIn('Body', '\n'.join(p.text for p in Document(self.out / 'input.docx').paragraphs))

    def test_simultaneous_md_and_docx_publication(self):
        if os.name == 'nt':
            self.skipTest('requires fork')
        c = self.converter
        first = self.inbox / 'a' / 'same.csv'
        second = self.inbox / 'b' / 'same.csv'
        first.parent.mkdir()
        second.parent.mkdir()
        first.write_text('first')
        second.write_text('second')
        ctx = multiprocessing.get_context('fork')
        barrier = ctx.Barrier(2)
        handler = mock.Mock()
        def convert(src, out):
            out.write_text(src.read_text())
            barrier.wait(timeout=5)
        handler.convert.side_effect = convert
        def run(src, docx):
            sys.argv = ['convert_pdf.py', str(src)] + (['--docx'] if docx else [])
            c.main()
        with mock.patch.object(c, '_load_plugins'), \
             mock.patch.dict(c.HANDLERS, {'.csv': handler}), \
             mock.patch.object(c, '_md_to_docx', side_effect=lambda md: md.with_suffix('.docx').write_bytes(b'docx')):
            processes = [ctx.Process(target=run, args=(first, False)),
                         ctx.Process(target=run, args=(second, True))]
            for process in processes:
                process.start()
            for process in processes:
                process.join(10)
            self.assertEqual([p.exitcode for p in processes], [0, 0])
        outputs = list(self.out.glob('*.md'))
        self.assertEqual({p.read_text() for p in outputs}, {'first', 'second'})
        self.assertEqual(next(p for p in outputs if p.read_text() == 'second').with_suffix('.docx').read_bytes(), b'docx')
