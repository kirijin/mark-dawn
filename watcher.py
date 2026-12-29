#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 kirijin <avel.ronin@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""mark-dawn watcher — monitors Inbox for new files, converts automatically.

Shared by every platform (Linux container, macOS brew/venv, macOS Apple
Container, Windows portable). All conversion goes through convert_pdf.py so
the conversion logic exists in exactly one place; this file only watches,
debounces, retries, and retains originals.

Env schema (same one every launcher passes):
  MARK_DAWN_INBOX_DIR    watch folder         (default ~/Documents/Inbox)
  MARK_DAWN_OUT_DIR      output folder        (default ~/Documents/Research)
  MARK_DAWN_FAILED_DIR   legacy failed-input folder (retained for compat; the
                         watcher keeps originals in the inbox on failure)
  MARK_DAWN_CONVERTER    convert_pdf.py path  (default: this script's directory)
  MARK_DAWN_PID          pid file to write    (Windows launcher relies on it)
  MARK_DAWN_STATE_FILE   JSON status file     (the `status` command reads it)
"""
import os, sys, time, json, subprocess, signal, threading, http.server, socketserver
import hashlib, sqlite3
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

_HOME = Path.home()
INBOX    = Path(os.environ.get("MARK_DAWN_INBOX_DIR",   str(_HOME / "Documents" / "Inbox")))
RESEARCH = Path(os.environ.get("MARK_DAWN_OUT_DIR",     str(_HOME / "Documents" / "Research")))
FAILED   = Path(os.environ.get("MARK_DAWN_FAILED_DIR",  str(_HOME / "Documents" / "Inbox_Failed")))
CONVERT  = Path(os.environ.get("MARK_DAWN_CONVERTER",   str(Path(__file__).resolve().parent / "convert_pdf.py")))
PID_FILE = Path(os.environ["MARK_DAWN_PID"]) if os.environ.get("MARK_DAWN_PID") else None
STATE_FILE = Path(os.environ["MARK_DAWN_STATE_FILE"]) if os.environ.get("MARK_DAWN_STATE_FILE") else None

INBOX_ROOT = str(INBOX.resolve())

DEBOUNCE = 3.0        # seconds without modification before a file is processed
RETRY_DELAY = 30.0    # base backoff between failed attempts
MAX_ATTEMPTS = 3      # attempts before reporting failure
# The timeout guards against hangs, not honest work: honest work is bounded
# by MARK_DAWN_MAX_PAGES, so the default scales with the page cap. Pure-scan
# OCR runs ~5s/page on the reference box; a 12s/page budget leaves ~2x
# headroom for slower machines. Floors at the shipped 900s. An explicit
# MARK_DAWN_CONVERT_TIMEOUT still wins.
_MAX_PAGES = int(os.environ.get("MARK_DAWN_MAX_PAGES", "50"))
_DEFAULT_CONVERT_TIMEOUT = max(900, _MAX_PAGES * 12)
CONVERT_TIMEOUT = int(os.environ.get("MARK_DAWN_CONVERT_TIMEOUT",
                                     str(_DEFAULT_CONVERT_TIMEOUT)))

SUPPORTED = {".pdf", ".djvu", ".tiff", ".tif", ".jpeg", ".jpg", ".png",
             ".bmp", ".webp", ".docx", ".xlsx", ".pptx", ".html", ".csv", ".rtf"}

# path -> {"seen": float, "attempts": int, "ready_at": float}
_pending = {}
_pending_lock = threading.Lock()
_state_lock = threading.Lock()
_inflight = {}
_executor = None

_state = {"pid": os.getpid(), "started": "", "inbox": str(INBOX),
          "pending": 0, "updated": "", "last": [], "status": "idle", "current": ""}


def log(msg):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)


def _save_state():
    if not STATE_FILE:
        return
    with _state_lock:
        try:
            with _pending_lock:
                _state["pending"] = len(_pending)
                _state["queue"] = [
                    {"path": str(p), "seen": info["seen"], "attempts": info["attempts"],
                     "ready_at": info["ready_at"]}
                    for p, info in _pending.items()
                ]
            _state["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
            tmp.write_text(json.dumps(_state, indent=1), encoding="utf-8")
            os.replace(tmp, STATE_FILE)
        except Exception:
            pass
        return


def _note_result(name, status, out):
    _state["last"] = ([
        {"time": time.strftime("%H:%M:%S"), "file": name,
         "status": status, "out": out}
    ] + _state["last"])[:5]


def _unique_path(directory: Path, name: str) -> Path:
    candidate = directory / name
    if not candidate.exists():
        return candidate
    stem, ext = os.path.splitext(name)
    for i in range(1, 10000):
        candidate = directory / f"{stem} ({i}){ext}"
        if not candidate.exists():
            return candidate
    return directory / f"{stem}.{int(time.time())}{ext}"


def _safe_inbox_path(p):
    """Reject symlinks in the inbox and paths escaping its pinned root."""
    try:
        root = INBOX.absolute()
        p = Path(p).absolute()
        relative = p.relative_to(root)
        if not relative.parts or root.is_symlink():
            return False
        current = root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return False
        return p.resolve(strict=True).is_relative_to(Path(INBOX_ROOT)) and p.is_file()
    except (OSError, RuntimeError, ValueError):
        return False


def _touch(p):
    p = Path(p)
    if p.name.startswith(".") or p.suffix.lower() not in SUPPORTED:
        return
    if not _safe_inbox_path(p):
        # A supported file that cannot be resolved (permissions, symlink,
        # vanished mid-scan) must not vanish silently: that is how an
        # environment-level block once hid an inbox for hours.
        log(f"Rejected unreadable or unsafe inbox entry, skipping: {p.name}")
        return
    with _pending_lock:
        if p not in _pending:
            _pending[p] = {"seen": time.time(), "attempts": 0, "ready_at": time.time() + DEBOUNCE}
            log(f"Detected: {p.name}")
        else:
            _pending[p]["seen"] = time.time()
            _pending[p]["ready_at"] = time.time() + DEBOUNCE
            _pending[p]["attempts"] = 0


def _stable_size(p, settle=0.5):
    """True when the file size is unchanged across `settle` seconds."""
    try:
        s1 = p.stat().st_size
    except OSError:
        return False
    time.sleep(settle)
    try:
        return p.stat().st_size == s1
    except OSError:
        return False


def _parse_output_name(stdout):
    """Last 'OK: <name>' line printed by convert_pdf.py."""
    for line in reversed((stdout or "").splitlines()):
        if line.startswith("OK: "):
            return line[4:].strip()
    return None


def _convert(path):
    """Convert one file. Returns Path on success, 'busy' when the lock is held
    elsewhere (retryable, never a failure), None on real failure."""
    if not _safe_inbox_path(path):
        log(f"Rejected unsafe inbox path: {path}")
        return None
    args = [sys.executable, str(CONVERT), str(path), "--json-result"]
    if path.parent.name.lower() == "2docx":
        args.append("--docx")
    try:
        result = subprocess.run(args, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                timeout=CONVERT_TIMEOUT)
    except subprocess.TimeoutExpired:
        log(f"Timeout: {path.name}")
        return None
    except Exception as e:
        log(f"Error: {path.name}: {e}")
        return None

    if result.returncode == 2:
        log(f"Busy (lock held), will retry: {path.name}")
        return "busy"  # retryable — NOT a failure, never counts toward Failed

    if result.returncode != 0:
        tail = (result.stderr or "").strip().splitlines()
        detail = tail[-1] if tail else f"exit {result.returncode}"
        log(f"FAIL: {path.name}: {detail}")
        return None

    try:
        payload = json.loads(result.stdout)
        name = payload["output"] if isinstance(payload, dict) else None
    except (ValueError, KeyError, TypeError):
        name = None
    if (not isinstance(name, str) or not name or name in (".", "..")
            or "/" in name or "\\" in name or "\0" in name
            or not name.endswith(".md")):
        name = None
    out = RESEARCH / name if name else None
    if out and out.exists():
        return out
    log(f"FAIL: {path.name}: conversion reported success but no output file")
    return None


def _quality_report(path):
    """Score a converted file against the structure gate.

    Writes `<name>.qc.json` next to the output and returns the error count.
    Never raises: a quality report must not be able to fail a conversion.
    """
    try:
        import mdclean
    except Exception:
        return None
    try:
        text = path.read_text(encoding="utf-8")
        findings = mdclean.analyze(text)
        errors = sum(1 for s, _c, _m in findings if s == "E")
        payload = {
            "file": path.name,
            "errors": errors,
            "warnings": len(findings) - errors,
            "findings": [{"severity": s, "code": c, "message": m}
                         for s, c, m in findings[:20]],
        }
        sidecar = path.with_name(path.name + ".qc.json")
        tmp = sidecar.with_name(sidecar.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        os.replace(tmp, sidecar)
        return errors
    except Exception as e:
        log(f"quality report failed for {path.name}: {e}")
        return None


def _report_final_failure(path):
    log(f"FAIL: {path.name} remains in inbox after {MAX_ATTEMPTS} attempts")
    _note_result(path.name, "failed", "")


def _handle_result(p, info, result):
    """Shared result dispatch: reschedule busy/changed, count real failures.

    Used by both the inline (workers == 1) loop and the thread-pool worker —
    the retry semantics must not drift between the two paths.
    """
    if result is True:
        return
    if isinstance(result, str):
        # Busy and changed inputs are rescheduled without counting a failure.
        info["ready_at"] = time.time() + (DEBOUNCE if result == "changed" else RETRY_DELAY)
        if result == "changed":
            info["attempts"] = 0
        with _pending_lock:
            _pending.setdefault(p, info)
        return
    info["attempts"] += 1
    if info["attempts"] < MAX_ATTEMPTS:
        info["ready_at"] = time.time() + RETRY_DELAY * info["attempts"]
        with _pending_lock:
            _pending.setdefault(p, info)
        log(f"Retry {info['attempts']}/{MAX_ATTEMPTS} in "
            f"{int(RETRY_DELAY * info['attempts'])}s: {p.name}")
    else:
        _report_final_failure(p)


def _worker(p, info):
    """Process one ready file in a worker thread; handle retry/busy/failed."""
    result = process_file(p)
    _handle_result(p, info, result)


def _fingerprint(path, max_bytes=None):
    """Hash the actual file and reject replacement or mutation while reading."""
    def identity(st):
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    digest = hashlib.sha256()
    with path.open("rb") as source:
        before = identity(os.fstat(source.fileno()))
        if max_bytes is not None and before[2] > max_bytes:
            raise ValueError("input too large")
        total = 0
        while chunk := source.read(1024 * 1024):
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise ValueError("input too large")
            digest.update(chunk)
        after = identity(os.fstat(source.fileno()))
    if before != after or after != identity(path.stat()):
        raise RuntimeError("source changed while hashing")
    return after, digest.hexdigest()


def _dedup_db(path):
    directory = RESEARCH / ".mark-dawn-processed"
    if directory.resolve().is_relative_to(INBOX.resolve()):
        raise RuntimeError("processed state must be outside the inbox")
    directory.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(os.fsencode(str(path.absolute()))).hexdigest()
    return directory / (key + ".sqlite3")


def process_file(path):
    if not _safe_inbox_path(path):
        log(f"Rejected unsafe inbox path: {path}")
        return False
    try:
        with closing(sqlite3.connect(_dedup_db(path), timeout=CONVERT_TIMEOUT + 30)) as db, db:
            db.execute("PRAGMA synchronous=EXTRA")
            db.execute("CREATE TABLE IF NOT EXISTS processed (source TEXT PRIMARY KEY, digest TEXT NOT NULL, output TEXT NOT NULL)")
            db.execute("BEGIN IMMEDIATE")
            if "output_digest" not in {col[1] for col in db.execute("PRAGMA table_info(processed)")}:
                db.execute("ALTER TABLE processed ADD COLUMN output_digest TEXT")
            if "docx_digest" not in {col[1] for col in db.execute("PRAGMA table_info(processed)")}:
                db.execute("ALTER TABLE processed ADD COLUMN docx_digest TEXT")
            source = str(path.absolute())
            row = db.execute("SELECT source, digest, output, output_digest, docx_digest FROM processed").fetchone()
            if row and row[0] != source:
                raise RuntimeError("processed-state path hash collision")
            try:
                if not _safe_inbox_path(path):
                    return False
                limit = int(os.environ.get("MARK_DAWN_MAX_INPUT_MB", "200")) * 1024 * 1024
                before = _fingerprint(path, limit)
            except RuntimeError:
                return "changed"
            if row and row[1] == before[1] and row[3]:
                try:
                    docx_ok = path.parent.name.lower() != "2docx" or (
                        row[4] and _fingerprint(Path(row[2]).with_suffix(".docx"))[1] == row[4])
                    if docx_ok and _fingerprint(Path(row[2]))[1] == row[3]:
                        return True
                except (OSError, RuntimeError):
                    pass
            # Numbered collision names can overlap even for different stems.
            output_db = _dedup_db(path).parent / "output-allocation.sqlite3"
            with closing(sqlite3.connect(output_db, timeout=CONVERT_TIMEOUT + 30)) as output_lock, output_lock:
                output_lock.execute("BEGIN IMMEDIATE")
                if not _safe_inbox_path(path):
                    return False
                result = _convert(path)
            try:
                after = _fingerprint(path, limit)
            except (OSError, RuntimeError):
                return "changed"
            if before != after:
                return "changed"
            if isinstance(result, str):
                return result
            if not isinstance(result, Path):
                return False
            output_digest = _fingerprint(result)[1]
            docx_digest = _fingerprint(result.with_suffix(".docx"))[1] if path.parent.name.lower() == "2docx" else None
            db.execute("INSERT OR REPLACE INTO processed (source, digest, output, output_digest, docx_digest) VALUES (?, ?, ?, ?, ?)",
                       (source, before[1], str(result.absolute()), output_digest, docx_digest))
            db.commit()
    except sqlite3.OperationalError as e:
        if getattr(e, "sqlite_errorcode", 0) & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            log(f"Busy (database lock held), will retry: {path.name}")
            return "busy"
        log(f"FAIL: {path.name}: processed state or source unavailable: {e}")
        return False
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as e:
        log(f"FAIL: {path.name}: processed state or source unavailable: {e}")
        return False
    if isinstance(result, Path):
        errors = _quality_report(result)
        if errors:
            log(f"WARN: {path.name} -> {result.name} "
                f"({errors} structure error(s), see {result.name}.qc.json)")
        else:
            log(f"OK: {path.name} -> {result.name}")
        _note_result(path.name, "ok", result.name)
        return True
    return False


def _requeue_if_absent(p, info, ready_at):
    with _pending_lock:
        if p not in _pending:
            info["ready_at"] = ready_at
            _pending[p] = info


def _process_pending(now):
    """One sweep of the pending queue. Returns the number of files handled."""
    handled = 0
    with _pending_lock:
        pending = list(_pending.items())
    for p, info in pending:
        if not _safe_inbox_path(p):
            with _pending_lock:
                if _pending.get(p) is info:
                    _pending.pop(p, None)
            continue
        if now < info["ready_at"]:
            continue
        if not _stable_size(p):
            with _pending_lock:
                if _pending.get(p) is info and now >= info["ready_at"]:
                    info["ready_at"] = now + 1.0
            continue
        with _pending_lock:
            if _pending.get(p) is not info or now < info["ready_at"]:
                continue
            _pending.pop(p, None)
        handled += 1
        _state["status"] = "converting"
        _state["current"] = p.name
        _save_state()
        result = process_file(p)
        _state["status"] = "idle"
        _state["current"] = ""
        _save_state()
        _handle_result(p, info, result)
    return handled


def _backlog():
    """Pick up files that were already in the inbox before we started."""
    try:
        for p in INBOX.rglob("*"):
            if p.is_dir():
                continue
            # Every non-directory entry goes through _touch: it filters by
            # suffix and logs entries it has to reject, so an unreadable
            # supported file is never silently dropped.
            _touch(p)
    except Exception as e:
        log(f"Backlog scan error: {e}")
    if _pending:
        log(f"Backlog: {len(_pending)} file(s) already in inbox")


class InboxHandler(FileSystemEventHandler):
    def on_created(self, e):
        if not e.is_directory:
            _touch(e.src_path)

    def on_moved(self, e):
        if not e.is_directory:
            _touch(e.dest_path)

    def on_modified(self, e):
        if not e.is_directory:
            _touch(e.src_path)


_STOP = False


def _request_stop(signum, frame):
    global _STOP
    _STOP = True



class _StatusHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0] not in ("/", "/status"):
            self.send_response(404)
            self.end_headers()
            return
        try:
            body = json.dumps(_state, ensure_ascii=False).encode("utf-8")
        except Exception:
            body = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _start_status_server(port):
    try:
        httpd = socketserver.ThreadingTCPServer(("127.0.0.1", port), _StatusHandler)
        httpd.daemon_threads = True
        log(f"Status endpoint: http://127.0.0.1:{port}/status")
        httpd.serve_forever()
    except Exception as e:
        log(f"Status server failed to start on port {port}: {e}")



def main():
    global _STOP
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    for d in (INBOX, RESEARCH):
        d.mkdir(parents=True, exist_ok=True)

    if PID_FILE:
        try:
            tmp = PID_FILE.with_name(PID_FILE.name + ".tmp")
            tmp.write_text(str(os.getpid()))
            tmp.rename(PID_FILE)
        except Exception as e:
            log(f"WARNING: could not write PID file: {e}")

    _state["started"] = time.strftime("%Y-%m-%d %H:%M:%S")
    log(f"mark-dawn watcher started (PID {os.getpid()})")
    log(f"Watching: {INBOX} (recursive)")
    log(f"Output:   {RESEARCH}")
    log("Failed inputs remain in the inbox")
    _save_state()

    handler = InboxHandler()
    observer = Observer()
    observer.schedule(handler, str(INBOX), recursive=True)
    observer.start()

    global _executor
    workers = int(os.environ.get("MARK_DAWN_WORKERS", "1"))
    if workers < 1:
        workers = 1
    _executor = ThreadPoolExecutor(max_workers=workers)
    log(f"Worker pool: {workers} concurrent conversion(s)")

    status_port = int(os.environ.get("MARK_DAWN_STATUS_PORT", "0"))
    if status_port > 0:
        threading.Thread(target=_start_status_server, args=(status_port,), daemon=True).start()


    _backlog()

    try:
        if workers == 1:
            while not _STOP:
                time.sleep(1.0)
                _process_pending(time.time())
                _save_state()
        else:
            while not _STOP:
                time.sleep(1.0)
                now = time.time()
                ready = []
                with _pending_lock:
                    for p, info in list(_pending.items()):
                        if not _safe_inbox_path(p):
                            del _pending[p]
                            continue
                        if now < info["ready_at"]:
                            continue
                        if not _stable_size(p):
                            info["ready_at"] = now + 1.0
                            continue
                        del _pending[p]
                        ready.append((p, info))
                for p, info in ready:
                    if len(_inflight) >= workers:
                        _requeue_if_absent(p, info, now + 1.0)
                        continue
                    fut = _executor.submit(_worker, p, info)
                    _inflight[fut] = p
                done = [f for f in list(_inflight) if f.done()]
                for f in done:
                    _inflight.pop(f, None)
                    try:
                        f.result()
                    except Exception as e:
                        log(f"worker error: {e}")
                _save_state()
    except KeyboardInterrupt:
        _request_stop(signal.SIGINT, None)

    log("Stopping watcher...")
    if _executor is not None:
        _executor.shutdown(wait=True, cancel_futures=False)
    observer.stop()
    observer.join()
    _state["stopped"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _save_state()
    if PID_FILE:
        try:
            PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    main()
