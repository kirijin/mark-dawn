"""Isolated tests for retained inbox files and durable watcher deduplication."""
import importlib.util
import os
import sys
import tempfile
import threading
import types
import unittest
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest import mock

watchdog = types.ModuleType('watchdog')
observers = types.ModuleType('watchdog.observers')
events = types.ModuleType('watchdog.events')
observers.Observer = object
events.FileSystemEventHandler = object
with mock.patch.dict(sys.modules, {'watchdog': watchdog, 'watchdog.observers': observers,
                                  'watchdog.events': events}):
    spec = importlib.util.spec_from_file_location('watcher_retention', Path(__file__).resolve().parent.parent / 'watcher.py')
    watcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watcher)


class Retention(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='watcher-retention-'))
        watcher.INBOX = self.root / 'inbox'
        watcher.RESEARCH = self.root / 'out'
        watcher.INBOX.mkdir()
        watcher.RESEARCH.mkdir()
        watcher.FAILED = self.root / 'failed'
        watcher.INBOX_ROOT = str(watcher.INBOX.resolve())
        watcher.STATE_FILE = None
        watcher._pending = {}
        self.source = watcher.INBOX / 'input.pdf'
        self.source.write_bytes(b'original')
        self.out = watcher.RESEARCH / 'result.fixture'
        self.out.write_text('output')

    def run_convert(self, side_effect=None):
        with mock.patch.object(watcher, '_convert', side_effect=side_effect or (lambda path: self.out)) as convert, \
             mock.patch.object(watcher, '_quality_report', return_value=0):
            result = watcher.process_file(self.source)
        return result, convert.call_count

    def test_retains_source_and_deduplicates_across_backlog(self):
        self.assertEqual(self.run_convert(), (True, 1))
        self.assertEqual(self.source.read_bytes(), b'original')
        watcher._backlog()
        self.assertEqual(self.run_convert(), (True, 0))
        self.source.write_bytes(b'changed!')
        self.assertEqual(self.run_convert(), (True, 1))

    def test_real_convert_preserves_source_and_closes_stdin(self):
        self.out = watcher.RESEARCH / 'result.md'
        self.out.write_text('output')
        result = types.SimpleNamespace(returncode=0, stdout='{"output":"result.md"}', stderr='')
        with mock.patch.object(watcher.subprocess, 'run', return_value=result) as run:
            self.assertEqual(watcher._convert(self.source), self.out)
        self.assertTrue(self.source.exists())
        self.assertEqual(run.call_args.kwargs['stdin'], watcher.subprocess.DEVNULL)

    def test_change_during_conversion_requeues_without_recording(self):
        def change(path):
            path.write_bytes(b'different')
            return self.out
        result, calls = self.run_convert(change)
        self.assertEqual(calls, 1)
        self.assertEqual(result, 'changed')
        self.assertEqual(self.run_convert(), (True, 1))

    def test_failure_retains_source_and_no_processed_record(self):
        self.assertEqual(self.run_convert(lambda p: None), (False, 1))
        self.assertTrue(self.source.exists())
        self.assertEqual(self.run_convert(), (True, 1))

    def test_modified_output_is_not_deduplicated(self):
        self.assertEqual(self.run_convert(), (True, 1))
        self.out.write_text('user modified output')
        self.assertEqual(self.run_convert(), (True, 1))
        self.assertEqual(self.out.read_text(), 'user modified output')

    def test_database_lock_timeout_is_busy_not_failure(self):
        error = sqlite3.OperationalError('database is locked')
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        with mock.patch.object(watcher.sqlite3, 'connect', side_effect=error):
            self.assertEqual(watcher.process_file(self.source), 'busy')

    def test_old_dedup_database_is_migrated_without_false_dedup(self):
        db_path = watcher._dedup_db(self.source)
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute('CREATE TABLE processed (source TEXT PRIMARY KEY, digest TEXT NOT NULL, output TEXT NOT NULL)')
            db.execute('INSERT INTO processed VALUES (?, ?, ?)',
                       (str(self.source.absolute()), watcher._fingerprint(self.source)[1], str(self.out)))
        self.assertEqual(self.run_convert(), (True, 1))
        self.assertEqual(self.run_convert(), (True, 0))

    def test_actual_lock_timeout_does_not_consume_attempt(self):
        db_path = watcher._dedup_db(self.source)
        real_connect = sqlite3.connect
        def short_connect(path, *args, **kwargs):
            kwargs['timeout'] = 0
            return real_connect(path, *args, **kwargs)
        watcher._pending[self.source] = {'seen': 0, 'attempts': 1, 'ready_at': 0}
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute('BEGIN EXCLUSIVE')
            with mock.patch.object(watcher.sqlite3, 'connect', side_effect=short_connect), \
                 mock.patch.object(watcher, '_stable_size', return_value=True):
                watcher._process_pending(9999999999)
        self.assertEqual(watcher._pending[self.source]['attempts'], 1)

    def test_database_failure_never_reports_success(self):
        with mock.patch.object(watcher.sqlite3, 'connect', side_effect=OSError('disk error')):
            self.assertFalse(watcher.process_file(self.source))
        self.assertEqual(self.run_convert(), (True, 1))

    def test_same_basename_distinct_sources_not_deduplicated(self):
        self.assertEqual(self.run_convert(), (True, 1))
        other = watcher.INBOX / 'other' / self.source.name
        other.parent.mkdir()
        other.write_bytes(b'original')
        self.source = other
        self.assertEqual(self.run_convert(), (True, 1))

    def test_concurrent_same_source_converts_once(self):
        gate = threading.Event()
        entered = threading.Event()
        calls = []
        results = []
        def convert(path):
            calls.append(path)
            entered.set()
            gate.wait(5)
            return self.out
        with mock.patch.object(watcher, '_convert', side_effect=convert), \
             mock.patch.object(watcher, '_quality_report', return_value=0):
            first = threading.Thread(target=lambda: results.append(watcher.process_file(self.source)))
            second = threading.Thread(target=lambda: results.append(watcher.process_file(self.source)))
            first.start()
            self.assertTrue(entered.wait(5))
            second.start()
            gate.set()
            first.join(10)
            second.join(10)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(len(calls), 1)
        self.assertEqual(results, [True, True])

    def test_unsafe_supported_entry_is_logged_not_silent(self):
        outside = self.root / 'outside.bin'
        outside.write_bytes(b'secret')
        link = watcher.INBOX / 'linked.pdf'
        link.symlink_to(outside)
        with mock.patch.object(watcher, 'log') as log:
            watcher._touch(link)
        self.assertTrue(
            any('Rejected' in str(c) for c in log.call_args_list),
            "a supported file failing the safety check must be logged, "
            "not silently dropped",
        )
        self.assertNotIn(link, watcher._pending)

    def test_failed_attempts_do_not_move_source(self):
        watcher._pending[self.source] = {'seen': 0, 'attempts': watcher.MAX_ATTEMPTS - 1, 'ready_at': 0}
        with mock.patch.object(watcher, '_stable_size', return_value=True), \
             mock.patch.object(watcher, 'process_file', return_value=False):
            watcher._process_pending(9999999999)
        self.assertTrue(self.source.exists())
        self.assertNotIn(self.source, watcher._pending)
        self.assertFalse(watcher.FAILED.exists())

    def test_change_during_queue_processing_is_requeued(self):
        watcher._pending[self.source] = {'seen': 0, 'attempts': 2, 'ready_at': 0}
        def mutate(path):
            path.write_bytes(b'changed content')
            return self.out
        with mock.patch.object(watcher, '_stable_size', return_value=True), \
             mock.patch.object(watcher, '_convert', side_effect=mutate):
            watcher._process_pending(9999999999)
        self.assertIn(self.source, watcher._pending)
        self.assertEqual(watcher._pending[self.source]['attempts'], 0)
        self.assertEqual(self.run_convert(), (True, 1))

    def test_replace_with_identical_content_is_not_marked(self):
        def replace(path):
            new = path.with_suffix('.new')
            new.write_bytes(path.read_bytes())
            path.rename(path.with_suffix('.old'))
            new.replace(path)
            return self.out
        self.assertEqual(self.run_convert(replace), ('changed', 1))
        self.assertEqual(self.run_convert(), (True, 1))

    def test_commit_failure_does_not_mark_success(self):
        class BadCommit(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError('commit failed')
        real_connect = sqlite3.connect
        def connect(path, *args, **kwargs):
            if Path(path).name != 'output-allocation.sqlite3':
                kwargs['factory'] = BadCommit
            return real_connect(path, *args, **kwargs)
        with mock.patch.object(watcher.sqlite3, 'connect', side_effect=connect):
            self.assertEqual(self.run_convert(), (False, 1))
        self.assertEqual(self.run_convert(), (True, 1))

    def test_source_key_collision_is_rejected(self):
        self.assertEqual(self.run_convert(), (True, 1))
        db = watcher._dedup_db(self.source)
        other = watcher.INBOX / 'other.pdf'
        other.write_bytes(b'original')
        self.source = other
        with mock.patch.object(watcher, '_dedup_db', return_value=db):
            self.assertEqual(self.run_convert(), (False, 0))

    def test_actual_subprocess_and_restart_backlog(self):
        script = self.root / 'converter.py'
        script.write_text('import json, os, pathlib, sys\n'
                          'assert sys.stdin.read() == ""\n'
                          'out = pathlib.Path(os.environ["MARK_DAWN_OUT_DIR"])\n'
                          'name = pathlib.Path(sys.argv[1]).stem + ".md"\n'
                          '(out / name).write_bytes(pathlib.Path(sys.argv[1]).read_bytes())\n'
                          'print(json.dumps({"output": name}))\n')
        with mock.patch.object(watcher, 'CONVERT', script), \
             mock.patch.dict(os.environ, {'MARK_DAWN_OUT_DIR': str(watcher.RESEARCH)}), \
             mock.patch.object(watcher, '_quality_report', return_value=0), \
             mock.patch.object(watcher, '_stable_size', return_value=True):
            watcher._backlog()
            watcher._process_pending(9999999999)
            self.assertEqual((watcher.RESEARCH / 'input.md').read_bytes(), b'original')
            watcher._pending = {}
            watcher._backlog()
            with mock.patch.object(watcher, '_convert', wraps=watcher._convert) as convert:
                watcher._process_pending(9999999999)
                convert.assert_not_called()
            self.source.write_bytes(b'new state')
            watcher._pending = {}
            watcher._backlog()
            watcher._process_pending(9999999999)
            self.assertEqual((watcher.RESEARCH / 'input.md').read_bytes(), b'new state')

    def test_outside_inbox_required_for_state(self):
        watcher.RESEARCH = watcher.INBOX / 'out'
        self.assertEqual(self.run_convert(), (False, 0))

    def test_colliding_output_names_are_serialized(self):
        other = watcher.INBOX / 'input (1).pdf'
        other.write_bytes(b'other')
        started = threading.Event()
        release = threading.Event()
        entered = []
        results = []
        def convert(path):
            entered.append(path.name)
            if len(entered) == 1:
                started.set()
                release.wait(5)
            return self.out
        with mock.patch.object(watcher, '_convert', side_effect=convert), \
             mock.patch.object(watcher, '_quality_report', return_value=0):
            first = threading.Thread(target=lambda: results.append(watcher.process_file(self.source)))
            second = threading.Thread(target=lambda: results.append(watcher.process_file(other)))
            first.start()
            self.assertTrue(started.wait(5))
            second.start()
            second.join(0.2)
            self.assertEqual(len(entered), 1)
            release.set()
            first.join(10)
            second.join(10)
        self.assertEqual(len(entered), 2)
        self.assertEqual(results, [True, True])

    def test_real_converter_csv_collision_and_dedup(self):
        converter = Path(__file__).resolve().parent.parent / 'convert_pdf.py'
        first = watcher.INBOX / 'input.csv'
        other = watcher.INBOX / 'nested' / 'input.csv'
        other.parent.mkdir()
        first.write_text('name,value\nalpha,one\n')
        other.write_text('name,value\nbeta,two\n')
        environment = {'MARK_DAWN_OUT_DIR': str(watcher.RESEARCH),
                       'MARK_DAWN_FAILED_DIR': str(watcher.FAILED)}
        with mock.patch.object(watcher, 'CONVERT', converter), \
             mock.patch.dict(os.environ, environment), \
             mock.patch.object(watcher, '_quality_report', return_value=0):
            self.assertTrue(watcher.process_file(first))
            self.assertTrue(watcher.process_file(other))
            outputs = sorted(watcher.RESEARCH.glob('*.md'))
            self.assertEqual(len(outputs), 2)
            self.assertTrue(any('alpha' in p.read_text() for p in outputs))
            self.assertTrue(any('beta' in p.read_text() for p in outputs))
            with mock.patch.object(watcher, '_convert', wraps=watcher._convert) as convert:
                self.assertTrue(watcher.process_file(first))
                convert.assert_not_called()
        self.assertTrue(first.exists() and other.exists())


if __name__ == '__main__':
    unittest.main()
