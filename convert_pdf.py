#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 kirijin <avel.ronin@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""mark-dawn converter — PDF, DjVu, images, office docs → markdown (or DOCX).

Single canonical pipeline shared by every platform (Linux container, macOS
brew/venv, macOS Apple Container, Windows portable). The launchers pass the
same env schema everywhere:

  MARK_DAWN_OUT_DIR      output folder          (default ~/Documents/Research)
  MARK_DAWN_FAILED_DIR   failed-input folder    (default ~/Documents/Inbox_Failed)
  MARK_DAWN_LANGS        OCR language pack      (default eng+rus+fra+deu+chi_sim+jpn)
  MARK_DAWN_MAX_PAGES    PDF/DjVu page limit    (default 50)
  MARK_DAWN_MAX_DIM      max rendered dimension px (default 2400)
  MARK_DAWN_DESKEW       deskew tilted pages before OCR (default 1)
  MARK_DAWN_RTL          flip RTL text to logical order (default 1)
  MARK_DAWN_XY_CUT       reorder OCR lines for multi-column layouts (default 1)
  MARK_DAWN_SCRIPT_FIX    auto-detect script per line for formatting (default 1)

Usage: convert_pdf.py FILE [--docx]
Exit codes: 0 ok, 1 failure, 2 busy (another conversion holds the lock).
"""
import errno, os, sys, shutil, subprocess, tempfile, time, hashlib, importlib, importlib.util, json
from contextlib import redirect_stdout
from pathlib import Path

# Embedded Python (Windows portable) controls sys.path via python312._pth,
# which does not auto-add the script directory. Ensure sibling modules
# (docx_styler) are importable regardless of the host's path setup.
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from rapidocr import RapidOCR
    from rapidocr.utils.typings import ModelType, OCRVersion
    HAS_RAPIDOCR = True
except ImportError:
    RapidOCR = None
    OCRVersion = None
    ModelType = None
    HAS_RAPIDOCR = False
# Some versions print an import warning to stdout; keep JSON output clean.
if "--json-result" in sys.argv:
    with redirect_stdout(sys.stderr):
        import fitz
        import pymupdf4llm
else:
    import fitz
    import pymupdf4llm
from PIL import Image as PImage
import docx_styler

# Optional: OpenCV + numpy for deskew (available via RapidOCR's deps).
try:
    import cv2
    HAS_CV2 = True
except ImportError:
    cv2 = None
    HAS_CV2 = False
try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    np = None
    HAS_NUMPY = False
import unicodedata

_HOME = Path.home()
OUT_DIR = Path(os.environ.get("MARK_DAWN_OUT_DIR",    str(_HOME / "Documents" / "Research")))
FAILED  = Path(os.environ.get("MARK_DAWN_FAILED_DIR",  str(_HOME / "Documents" / "Inbox_Failed")))
OUT_DIR.mkdir(parents=True, exist_ok=True)
FAILED.mkdir(parents=True, exist_ok=True)

OCRLANGS   = os.environ.get("MARK_DAWN_LANGS", "eng+rus+fra+deu+chi_sim+jpn")
MAX_PAGES  = int(os.environ.get("MARK_DAWN_MAX_PAGES", "50"))
DESKEW     = os.environ.get("MARK_DAWN_DESKEW", "1") == "1"
RTL_FIX    = os.environ.get("MARK_DAWN_RTL", "1") == "1"
XY_CUT     = os.environ.get("MARK_DAWN_XY_CUT", "1") == "1"
SCRIPT_FIX = os.environ.get("MARK_DAWN_SCRIPT_FIX", "1") == "1"
MAX_DIM    = int(os.environ.get("MARK_DAWN_MAX_DIM",   "2400"))


IMAGE_EXTS = {".tiff", ".tif", ".jpeg", ".jpg", ".png", ".bmp", ".webp"}
DOC_EXTS   = {".docx", ".xlsx", ".pptx", ".html", ".csv", ".rtf"}

# ---------------------------------------------------------------------------
# Plugin system for handlers
# ---------------------------------------------------------------------------
# A handler is any object with `.extensions` (set of suffixes) and
# `.convert(file_path, out_md)`. Built-ins register first; plugins (entry
# points, local dir, MARK_DAWN_PLUGINS) can override them.
HANDLERS = {}


class _BuiltinHandler:
    def __init__(self, name, extensions, func_name):
        self.name = name
        self.extensions = {e.lower() for e in extensions}
        self.func_name = func_name

    def convert(self, file_path, out_md):
        globals()[self.func_name](file_path, out_md)


def _register_handler(handler):
    for ext in getattr(handler, "extensions", ()) or ():
        HANDLERS[str(ext).lower()] = handler


def _load_plugins():
    """Discover and register handlers from entry points, local dir, and env."""
    # 1. Python entry points (pip-installed packages).
    try:
        from importlib.metadata import entry_points
        eps = entry_points()
        group = eps.get("mark_dawn.handlers", []) if hasattr(eps, "get") else []
        try:
            group = eps.select(group="mark_dawn.handlers")
        except Exception:
            pass
        for ep in group:
            try:
                _register_handler(ep.load())
            except Exception as e:
                print(f"plugin load failed ({ep.name}): {e}", file=sys.stderr)
    except Exception:
        pass
    # 2. Local plugin directory.
    local_dir = Path(os.environ.get(
        "MARK_DAWN_PLUGIN_DIR",
        str(Path.home() / ".config" / "mark-dawn" / "plugins"))).expanduser()
    if local_dir.is_dir():
        for py in sorted(local_dir.glob("*.py")):
            try:
                spec = importlib.util.spec_from_file_location(py.stem, py)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                h = getattr(mod, "HANDLER", None)
                if h is None and hasattr(mod, "register"):
                    h = mod.register()
                if h is not None:
                    _register_handler(h)
            except Exception as e:
                print(f"plugin load failed ({py}): {e}", file=sys.stderr)
    # 3. Env-specified modules.
    for modname in os.environ.get("MARK_DAWN_PLUGINS", "").split(","):
        modname = modname.strip()
        if not modname:
            continue
        try:
            mod = importlib.import_module(modname)
            h = getattr(mod, "HANDLER", None)
            if h is None and hasattr(mod, "register"):
                h = mod.register()
            if h is not None:
                _register_handler(h)
        except Exception as e:
            print(f"plugin load failed ({modname}): {e}", file=sys.stderr)


# Register built-ins.
for _h in (_BuiltinHandler("pdf", {".pdf"}, "_handle_pdf"),
           _BuiltinHandler("djvu", {".djvu"}, "_handle_djvu"),
           _BuiltinHandler("image", IMAGE_EXTS, "_handle_image"),
           _BuiltinHandler("doc", DOC_EXTS, "_handle_doc")):
    _register_handler(_h)

# Windows portable layout: <install>/scripts/convert_pdf.py → <install>/.msys2
_INSTALL_DIR = Path(__file__).resolve().parent.parent
_MSYS2_MINGW = _INSTALL_DIR / ".msys2" / "mingw64" / "bin"
_MSYS2_USR   = _INSTALL_DIR / ".msys2" / "usr" / "bin"


def _build_env():
    """Subprocess env; prepends MSYS2 dirs when a portable Windows install is detected."""
    env = os.environ.copy()
    extra = [d for d in (str(_MSYS2_MINGW), str(_MSYS2_USR)) if Path(d).is_dir()]
    if extra:
        env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    return env


def _unique_path(directory: Path, name: str) -> Path:
    """Collision-safe name: report.md, report (1).md, report (2).md, ..."""
    candidate = directory / name
    if not os.path.lexists(candidate):
        return candidate
    stem, ext = os.path.splitext(name)
    for i in range(1, 10000):
        candidate = directory / f"{stem} ({i}){ext}"
        if not os.path.lexists(candidate):
            return candidate
    raise RuntimeError(f"Could not allocate a unique name for {name} in {directory}")


def _pid_alive(pid):
    """Best-effort liveness check; falls back to alive on uncertain platforms."""
    if os.name == "nt":
        # Windows os.kill(pid, 0) may terminate the target process.
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        # PermissionError => process exists but isn't ours; treat as alive.
        # On Windows os.kill semantics differ, so err on the side of "alive".
        return True


def _lock_path(file_path):
    """Lock keyed on the resolved input identity, not just the basename."""
    identity = str(Path(file_path).resolve())
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    return OUT_DIR / (".%s.lock" % digest)


def _acquire_lock(file_path):
    """Serialize lock creation and dead-owner recovery; uncertain owners are busy.

    Returns the lock path, or None if another (live) conversion holds it.
    """
    lock = _lock_path(file_path)
    guard = lock.with_name(lock.name + ".guard")
    guard_fd = os.open(guard, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(guard_fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(guard_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(guard_fd)
        return None
    try:
        try:
            owner_raw = lock.read_text().strip()
        except FileNotFoundError:
            owner_raw = None
        except (OSError, UnicodeError):
            return None
        if owner_raw is not None:
            if not owner_raw.isascii() or not owner_raw.isdigit():
                return None
            owner = int(owner_raw)
            if owner <= 0 or _pid_alive(owner):
                return None
            lock.unlink(missing_ok=True)
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return None
        try:
            data = str(os.getpid()).encode()
            if os.write(fd, data) != len(data):
                raise OSError("short lock write")
        except BaseException:
            lock.unlink(missing_ok=True)
            raise
        finally:
            os.close(fd)
        return lock
    finally:
        os.close(guard_fd)


def _release_lock(lock):
    try:
        lock.unlink(missing_ok=True)
    except Exception:
        pass



def _clean_markdown(text: str) -> str:
    """Deterministic cleanup of generated markdown (OCR-friendly).

    Structure repair (page de-noise, heading normalization, paragraph join,
    table repair) lives in mdclean.clean — this function only keeps the
    original NFKC + blank-collapse behaviour for callers that bypass the
    full pipeline.
    """
    import re, unicodedata
    text = unicodedata.normalize("NFKC", text)
    # De-hyphenate line-broken words (common OCR artifact).
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)
    lines = [ln.rstrip() for ln in text.split("\n")]
    out = []
    blanks = 0
    for ln in lines:
        if ln == "":
            blanks += 1
            if blanks <= 2:
                out.append(ln)
        else:
            blanks = 0
            out.append(ln)
    text = "\n".join(out).rstrip("\n") + "\n"
    return text


def _llm_cleanup(text: str) -> str:
    """Optional LLM cleanup pass; no-op unless configured."""
    url = os.environ.get("MARK_DAWN_LLM_URL", "").strip()
    if not url:
        return text
    try:
        import urllib.request, json as _json
        data = _json.dumps({"text": text}).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            payload = _json.loads(resp.read().decode("utf-8"))
        return payload.get("text", text)
    except Exception as e:
        print(f"LLM cleanup failed, keeping cleaned markdown: {e}", file=sys.stderr)
        return text


def _atomic_write(path: Path, text: str, *, ocr: bool = False,
                  source: "str | None" = None,
                  page_count: "int | None" = None,
                  run_clean: bool = True):
    """Clean, optionally keep raw, then atomically replace the output.

    `run_clean` runs the full mdclean pipeline (page de-noise, heading
    normalization, paragraph join, table repair) and appends YAML frontmatter
    carrying provenance. Callers that already produced clean markdown can pass
    run_clean=False to keep only the legacy NFKC + blank-collapse pass.
    """
    if not text.strip():
        raise ValueError("Conversion produced no text")
    raw = text
    if run_clean and text.strip():
        import mdclean
        meta = {}
        if source:
            meta["source"] = source
        if page_count:
            meta["pages"] = page_count
        if ocr:
            meta["ocr"] = True
        meta["converted"] = time.strftime("%Y-%m-%d")
        try:
            text = mdclean.clean(text, ocr=ocr, meta=meta,
                                 title=path.stem.replace("_", " "))
        except Exception as e:
            print(f"mdclean failed, falling back to basic cleanup: {e}",
                  file=sys.stderr)
            text = _clean_markdown(text)
    else:
        text = _clean_markdown(text)
    if os.environ.get("MARK_DAWN_LLM_CLEANUP") == "1":
        text = _llm_cleanup(text)
    if not text.strip():
        raise ValueError("Conversion produced no text after cleanup")
    if os.environ.get("MARK_DAWN_KEEP_RAW") == "1":
        try:
            path.with_name(path.name + ".raw").write_text(raw, encoding="utf-8")
        except OSError:
            pass
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)  # atomic on the same filesystem; no unlink window


def _pdf_text_ratio(path):
    """Return (avg chars/page, page count). <100 → scanned."""
    d = fitz.open(str(path))
    n = len(d)
    if n > MAX_PAGES:
        d.close()
        raise ValueError(f"PDF has {n} pages; limit is {MAX_PAGES} (MARK_DAWN_MAX_PAGES)")
    t = sum(len(p.get_text()) for p in d)
    d.close()
    return t / n if n else 0, n


# ---------------------------------------------------------------------------
# Text-layer quality gate. A scanned-then-OCR'd PDF can carry a poor hidden
# text layer (inter-letter spaces: "M uham m ad", "com plete") that passes
# the chars/page ratio but yields garbage markdown. Mechanism inspired by
# pdf2epub-ai: treat the hidden layer as a hint, not ground truth. The gate
# requires BOTH a broken-spacing signature AND dominant page images (the
# fingerprint of a scan+OCR pipeline) before falling back to OCR, so
# born-digital documents with terse or formula-heavy text are never rerouted.
# Fail-open by design: any evaluation failure returns True and keeps the
# legacy routing -- the gate is an optimization, not a gatekeeper.
# ---------------------------------------------------------------------------

_SINGLE_LETTER_STOP = set(
    "a i o in of to on it is as at be by do if my no so up us an or we and и в с к у о я".split()
)
_QUALITY_SAMPLE_PAGES = 5
_QUALITY_MIN_TOKENS_PER_PAGE = 30
_BROKEN_SINGLE_RATIO = 0.08  # >8% single-letter non-stopword tokens = broken
_LONG_TOKEN_RATIO = 0.04  # <4% words of 8+ letters = spacing destroyed words


def _text_layer_trustworthy(path, sample_pages=_QUALITY_SAMPLE_PAGES):
    """True when the embedded text layer reads like real prose."""
    try:
        import re
        import string

        d = fitz.open(str(path))
        try:
            n = len(d)
            if n == 0:
                return True
            step = max(1, n // (sample_pages + 1))
            page_indices = list(range(step, n, step))[:sample_pages]
            single_bad = total = long_words = scan_like = checked = 0
            for i in page_indices:
                page = d[i]
                tokens = re.findall(r"\S+", page.get_text())
                # scan fingerprint: one image covering most of the page
                scan_like_page = False
                for info in page.get_image_info():
                    bbox = info.get("bbox")
                    if not bbox:
                        continue
                    iw = max(bbox[2] - bbox[0], 1)
                    ih = max(bbox[3] - bbox[1], 1)
                    if (iw * ih) / (page.rect.width * page.rect.height) > 0.7:
                        scan_like_page = True
                        break
                if len(tokens) < _QUALITY_MIN_TOKENS_PER_PAGE:
                    if scan_like_page:
                        scan_like += 1
                        checked += 1
                    continue
                checked += 1
                if scan_like_page:
                    scan_like += 1
                for tok in tokens:
                    total += 1
                    core = tok.strip(string.punctuation + "«»…—–\"'")
                    alpha = sum(ch.isalpha() for ch in core)
                    if 0 < len(core) <= 2 and alpha == 1:
                        if core.lower() not in _SINGLE_LETTER_STOP:
                            single_bad += 1
                    if len(core) >= 8 and alpha >= 6:
                        long_words += 1
            if checked == 0 or total < 100:
                return True  # not enough signal; defer to the ratio gate
            broken_ratio = single_bad / total
            long_ratio = long_words / total
            text_broken = (
                broken_ratio > _BROKEN_SINGLE_RATIO
                or long_ratio < _LONG_TOKEN_RATIO
            )
            mostly_scan = scan_like >= (checked + 1) // 2
            return not (text_broken and mostly_scan)
        finally:
            d.close()
    except Exception:
        return True




# ---------------------------------------------------------------------------
# Deskew (ported from datalab-to/indra estimate_skew; pure OpenCV, no model)
# ---------------------------------------------------------------------------
# Straightens a page tilted by up to 45 degrees before OCR.  Indra's
# estimate_skew: search the angle whose horizontal ink profile changes most
# sharply row to row.  Pure OpenCV, no model, ~8 ms/page on a thumbnail.
_DESKEW_MAX = 45.0
_DESKEW_MIN = 0.3


def _ink_thumb(gray, side):
    h, w = gray.shape
    s = side / max(h, w)
    small = cv2.resize(gray, (max(1, round(w * s)), max(1, round(h * s))),
                       interpolation=cv2.INTER_AREA)
    return 255 - small


def _row_sharpness(ink, a):
    size = (ink.shape[1], ink.shape[0])
    M = cv2.getRotationMatrix2D((size[0] / 2, size[1] / 2), a, 1.0)
    r = cv2.warpAffine(ink, M, size)
    p = r.sum(1, dtype=np.int64).astype(np.float64)
    return float(((p[1:] - p[:-1]) ** 2).sum())


def _estimate_skew(gray):
    """Degrees (counter-clockwise) that straighten the text rows. 0.0 if blank."""
    if not HAS_CV2 or not HAS_NUMPY:
        return 0.0
    fine = _ink_thumb(gray, 800)
    if fine.mean() < 0.003 * 255:
        return 0.0
    coarse = _ink_thumb(gray, 400)
    grid = np.arange(-_DESKEW_MAX, _DESKEW_MAX + 1e-6, 2.0)
    scores = list(map(lambda a: _row_sharpness(coarse, a), grid))
    starts = {0.0, *(float(grid[i]) for i in np.argsort(scores)[-2:])}
    near = [a for a0 in starts for a in np.arange(a0 - 2.0, a0 + 2.0 + 1e-6, 0.5)]
    seen = dict.fromkeys(near)
    seen.update(zip(seen, map(lambda a: _row_sharpness(fine, a), list(seen))))
    a1 = max(near, key=seen.__getitem__)
    last = np.arange(a1 - 0.5, a1 + 0.5 + 1e-6, 0.1)
    vals = list(map(lambda a: _row_sharpness(fine, a), last))
    return float(max(zip(last, vals), key=lambda av: av[1])[0])


def _deskew_pil(img):
    """Deskew a PIL image; return (deskewed_image, angle).  No-op if < 0.3 deg
    or if OpenCV/numpy are unavailable."""
    if not HAS_CV2 or not HAS_NUMPY:
        return img, 0.0
    arr = np.array(img)
    if arr.ndim == 3:
        gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
    else:
        gray = arr
        arr = cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB)
    angle = _estimate_skew(gray)
    if abs(angle) < _DESKEW_MIN:
        return img, 0.0
    h, w = gray.shape
    M = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    rotated = cv2.warpAffine(arr, M, (w, h), flags=cv2.INTER_LINEAR,
                            borderMode=cv2.BORDER_REPLICATE)
    return PImage.fromarray(rotated), angle


# ---------------------------------------------------------------------------
# RTL text flip (ported from datalab-to/indra rtl.py; pure Python, no model)
# ---------------------------------------------------------------------------
# RapidOCR emits RTL text in visual order (left-to-right).  This flips it to
# logical order using a small subset of the Unicode bidi algorithm (UAX #9).

_MIRROR = dict(zip("()[]{}<>«»‹›", ")(][}{><»«›‹"))
_PRESENTATION = ((0xFB1D, 0xFDFF), (0xFE70, 0xFEFF))
_TATWEEL = "ـ"


def _is_rtl(c):
    return unicodedata.bidirectional(c) in ("R", "AL")


def _is_ltr(c):
    return unicodedata.bidirectional(c) in ("L", "EN", "AN")


def _has_rtl(text):
    return any(_is_rtl(c) for c in text)


def _rtl_base(text):
    r = sum(_is_rtl(c) for c in text)
    lt = sum(unicodedata.bidirectional(c) == "L" for c in text)
    return r > lt


def _clusters(text):
    out = []
    for c in text:
        if out and unicodedata.category(c) in ("Mn", "Me"):
            out[-1] += c
        else:
            out.append(c)
    return out


def _kind(cl):
    c = cl[0]
    return "R" if _is_rtl(c) else "L" if _is_ltr(c) else "N"


def _runs(kinds, strong, stop):
    spans, start, last = [], None, None
    for i, k in enumerate(kinds + ["#"]):
        if k == strong:
            if start is None:
                start = i
            last = i
        elif k in stop or k == "#":
            if start is not None:
                spans.append((start, last + 1))
            start = last = None
    return spans


def _flip_rtl(text):
    """Flip RTL text from visual order to logical order (self-inverse)."""
    if not _has_rtl(text):
        return text
    cls = _clusters(text)
    kinds = [_kind(c) for c in cls]
    if _rtl_base(text):
        units = []
        spans = _runs(kinds, "L", {"R"})
        i = 0
        for a, b in spans + [(len(cls), len(cls))]:
            for j in range(i, a):
                cl = cls[j]
                units.append(_MIRROR.get(cl[0], cl[0]) + cl[1:])
            if a < b:
                units.append("".join(cls[a:b]))
            i = b
        return "".join(reversed(units))
    out = list(cls)
    for a, b in _runs(kinds, "R", {"L"}):
        seg = cls[a:b][::-1]
        out[a:b] = [_MIRROR.get(c[0], c[0]) + c[1:] for c in seg]
    return "".join(out)


# ---------------------------------------------------------------------------
# XY-cut reading order (ported from datalab-to/indra order_xycut; pure numpy)
# ---------------------------------------------------------------------------
# Reorders OCR text lines for multi-column layouts.  RapidOCR returns lines in
# detection order (col1-row1, col2-row1, col1-row2, ...); XY-cut produces
# reading order (col1-row1, col1-row2, ..., col2-row1, col2-row2, ...).


def _xy_cut_order(boxes):
    """Recursive XY-cut: returns list of indices in reading order.

    boxes: (N, 4) array of [x0, y0, x1, y1].  Splits at the widest
    whitespace gap on either axis; horizontal cut puts upper part first,
    vertical cut puts left part first.  Falls back to top-down when no gap.
    """
    if not HAS_NUMPY:
        return list(range(len(boxes)))
    import numpy as np
    boxes = np.asarray(boxes, dtype=np.float64).reshape(-1, 4)
    n = len(boxes)
    if n <= 1:
        return list(range(n))

    def best_cut(b, axis):
        lo = b[:, 1] if axis == 1 else b[:, 0]
        hi = b[:, 3] if axis == 1 else b[:, 2]
        o = np.argsort(lo)
        end = hi[o[0]]
        best_gap, best_k = 0.0, -1
        for k in range(1, len(o)):
            gap = lo[o[k]] - end
            if gap > best_gap:
                best_gap, best_k = gap, k
            end = max(end, hi[o[k]])
        return best_gap, best_k, o

    def rec(ids):
        if len(ids) <= 1:
            return list(ids)
        b = boxes[ids]
        gy, ky, oy = best_cut(b, 1)
        gx, kx, ox = best_cut(b, 0)
        if ky < 0 and kx < 0:
            # top-down fallback
            cy = (b[:, 1] + b[:, 3]) / 2
            h = np.median(b[:, 3] - b[:, 1])
            return [ids[i] for i in sorted(range(len(ids)),
                                           key=lambda i: (round(cy[i] / max(h * 0.5, 1e-3)), b[i, 0]))]
        if gy >= gx:
            k, o = ky, oy
        else:
            k, o = kx, ox
        return rec([ids[i] for i in o[:k]]) + rec([ids[i] for i in o[k:]])

    return rec(list(range(n)))


# ---------------------------------------------------------------------------
# Script detection (pure Python, Unicode ranges; no model)
# ---------------------------------------------------------------------------
# Detects the dominant script of a text line using Unicode code-point ranges.
# Used to apply script-specific formatting (CJK no spaces, RTL flip already
# handled separately).


def _detect_script(text):
    """Return dominant script name: 'cjk', 'rtl', 'latin', or 'other'."""
    if not text or not text.strip():
        return "latin"
    counts = {"cjk": 0, "rtl": 0, "latin": 0, "other": 0}
    for c in text:
        cp = ord(c)
        if not c.isalpha():
            continue
        if _is_rtl(c):
            counts["rtl"] += 1
        elif (0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF
              or 0x3040 <= cp <= 0x309F or 0x30A0 <= cp <= 0x30FF
              or 0xAC00 <= cp <= 0xD7AF):
            counts["cjk"] += 1
        elif c.isascii() and c.isalpha():
            counts["latin"] += 1
        else:
            counts["other"] += 1
    return max(counts, key=counts.get)


def _format_by_script(text, script):
    """Apply script-specific formatting to an OCR text line."""
    if script == "cjk":
        # CJK: remove spaces between CJK characters (Indra-style)
        import re
        # Join CJK chars without space, keep spaces around Latin
        return re.sub(r"(?<=[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af])\s+(?=[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af])", "", text)
    return text


# ---------------------------------------------------------------------------
# RapidOCR engine (lightweight, cross-platform, no Tesseract)
# ---------------------------------------------------------------------------

_LANG_MAP = {
    "eng": "en", "rus": "cyrillic", "fra": "french", "deu": "german",
    "chi_sim": "ch", "jpn": "japan", "spa": "es", "ita": "it",
    "por": "pt", "ara": "arabic", "kor": "korean",
}

# Scripts the bundled PP-OCRv6 small rec model cannot serve (its supported
# set is latin-script + ch + japan + chinese_cht). These fall to the V5
# per-script models, which rapidocr only ships in mobile/server tiers.
_V5_LANGS = {"cyrillic", "arabic", "devanagari", "el", "eslav", "korean",
             "ta", "te", "th"}


def _primary_rapidocr_lang():
    """Pick the primary RapidOCR (lang_type, OCRVersion, ModelType) from
    MARK_DAWN_LANGS."""
    if OCRVersion is None:
        return "en", None, None
    codes = [c.strip() for c in OCRLANGS.replace("+", ",").split(",") if c.strip()]
    mapped = [_LANG_MAP.get(c, c) for c in codes]
    # Prefer first non-english, else first.
    primary = mapped[0] if mapped else "en"
    for m in mapped:
        if m not in ("en", "ch"):
            primary = m
            break
    if primary in _V5_LANGS:
        # V5 per-script rec models exist only in mobile/server tiers; the
        # default `small` tier resolves to no model ("Invalid OCR
        # configuration" on first page). V5 models are fetched on first use
        # (or pre-seeded into the image); V6 small cannot serve these scripts.
        return primary, OCRVersion.PPOCRV5, ModelType.MOBILE
    return primary, OCRVersion.PPOCRV6, ModelType.SMALL


def _make_rapidocr_engine():
    if not HAS_RAPIDOCR:
        raise RuntimeError("rapidocr is not installed")
    lang, version, model_type = _primary_rapidocr_lang()
    try:
        if version is None:
            return RapidOCR()
        return RapidOCR(params={"Rec.lang_type": lang, "Rec.ocr_version": version,
                                "Rec.model_type": model_type})
    except Exception:
        return RapidOCR()


def _rapidocr_text(images):
    """Run RapidOCR over a list of PIL images; return joined markdown text."""
    engine = _make_rapidocr_engine()
    parts = []
    for i, img in enumerate(images):
        try:
            # Deskew tilted pages before OCR (Indra-style, pure OpenCV).
            if DESKEW and HAS_CV2:
                img, angle = _deskew_pil(img)
                if angle and abs(angle) >= _DESKEW_MIN:
                    print("Deskewed page %d by %.1f deg" % (i + 1, angle),
                          file=sys.stderr)
            out = engine(img)
            txts = getattr(out, "txts", None) or []
            boxes = getattr(out, "boxes", None)
            if txts:
                # XY-cut: reorder lines for multi-column layouts.  Compute the
                # order on the FULL parallel arrays (txts/boxes) so empty text
                # entries don't desync indices, then drop empties afterwards.
                if XY_CUT and HAS_NUMPY and boxes is not None and len(boxes) == len(txts):
                    bboxes = []
                    for b in boxes:
                        pts = np.array(b, dtype=float).reshape(-1, 2)
                        bboxes.append([pts[:, 0].min(), pts[:, 1].min(),
                                       pts[:, 0].max(), pts[:, 1].max()])
                    order = _xy_cut_order(bboxes)
                    ordered = [txts[i] for i in order]
                else:
                    ordered = list(txts)
                lines = [t for t in ordered if t and t.strip()]
                # RTL flip.
                if RTL_FIX:
                    lines = [_flip_rtl(t) for t in lines]
                # Script-aware formatting (CJK space removal, etc.).
                if SCRIPT_FIX:
                    lines = [_format_by_script(t, _detect_script(t)) for t in lines]
                text = "\n".join(lines)
            else:
                md = getattr(out, "to_markdown", None)
                text = str(md()) if callable(md) else ""
                # RapidOCR's to_markdown emits a localized "no text detected"
                # placeholder when detection is empty; drop it so empty pages
                # yield empty output rather than a localized message.
                if text and ("没有检测到" in str(text) or "未检测" in str(text)):
                    text = ""
                if text and RTL_FIX:
                    text = _flip_rtl(text)
            if text and text.strip():
                parts.append("## Page %d\n\n%s" % (i + 1, text.strip()))
        except Exception as e:
            raise RuntimeError("RapidOCR failed on page %d: %s" % (i + 1, e)) from e
    return "\n\n".join(parts)


def _ocr_with_rapidocr(images, out_md, source: "str | None" = None):
    text = _rapidocr_text(images)
    _atomic_write(out_md, text, ocr=True,
                  source=source, page_count=len(images))
    print("OCR complete (RapidOCR). Converting to Markdown...")


def _md_to_docx(md_path):
    """Build a styled docx from markdown via python-docx (or pandoc fallback)."""
    from docx_styler import HAS_PYDOCX
    docx = md_path.with_suffix(".docx")
    if HAS_PYDOCX:
        md_text = md_path.read_text(encoding="utf-8")
        docx_styler.markdown_to_docx(md_text, docx)
        print(f"  Also wrote {docx.name} (python-docx, styled)")
    elif shutil.which("pandoc"):
        subprocess.run(["pandoc", str(md_path), "-o", str(docx)],
                       capture_output=True, timeout=120, check=True)
        print(f"  Also wrote {docx.name} (pandoc fallback)")
    else:
        raise RuntimeError("--docx needs python-docx or pandoc")


def _pdf_markdown(path, pages=None):
    """Convert a digital PDF to markdown with page provenance preserved.

    pymupdf4llm emits no page markers by default, so page-aware de-noise (a
    running header repeated on every page) has nothing to key on. Requesting
    per-page chunks and injecting `<!-- page N -->` gives mdclean the
    structure it needs while keeping the marker out of the heading tree.

    The chunk metadata key differs by parser: the text parser reports `page`,
    the OCR-backed one reports `page_number`. Both are accepted.
    """
    chunks = pymupdf4llm.to_markdown(str(path), pages=pages, page_chunks=True)
    if isinstance(chunks, str):  # older return shape; nothing to key on
        return chunks
    out = []
    for chunk in chunks or []:
        if not isinstance(chunk, dict):
            out.append(str(chunk))
            continue
        meta = chunk.get("metadata") or {}
        text = (chunk.get("text") or "").strip()
        if not text:
            continue
        number = meta.get("page") or meta.get("page_number")
        marker = "<!-- page %s -->" % number if number else None
        out.append((marker + "\n\n" + text).strip() if marker else text)
    return "\n\n".join(out)


def _handle_pdf(file_path, out_md):
    avg, n = _pdf_text_ratio(file_path)
    if n == 0:
        print("PDF has no pages; nothing to convert.", file=sys.stderr)
        sys.exit(1)
    # Belt-and-braces at the handler boundary: _pdf_text_ratio already raises,
    # but tests (and future refactors) can bypass it — the cap must hold here
    # regardless of how the page count was obtained.
    if n > MAX_PAGES:
        raise ValueError(f"PDF has {n} pages; limit is {MAX_PAGES} (MARK_DAWN_MAX_PAGES)")
    if avg > 100 and _text_layer_trustworthy(file_path):
        md = _pdf_markdown(file_path, pages=None)
        _atomic_write(out_md, md, source=file_path.name, page_count=n)
        print(f"Digital PDF ({int(avg)} chars/page). Converting via pymupdf4llm...")
        return
    if avg > 100:
        print(
            f"Digital PDF ({int(avg)} chars/page) but the embedded text layer "
            "looks like broken OCR; re-reading pages via OCR instead..."
        )

    print(f"Scanned PDF ({int(avg)} chars/page). Rendering pages for OCR...")
    doc = fitz.open(str(file_path))
    ppi = 200
    zoom = ppi / 72
    images = []
    for i in range(n):
        pix = doc[i].get_pixmap(matrix=fitz.Matrix(zoom, zoom))
        w, h = pix.width, pix.height
        if w > MAX_DIM or h > MAX_DIM:
            s = min(MAX_DIM / w, MAX_DIM / h)
            pix = doc[i].get_pixmap(matrix=fitz.Matrix(zoom * s, zoom * s))
        # Materialise pixels into a PIL image before the pixmap is freed.
        img = PImage.frombytes("RGB", (pix.width, pix.height), pix.samples)
        images.append(img)
    doc.close()

    if not images:
        print("No pages rendered; nothing to convert.", file=sys.stderr)
        sys.exit(1)

    _ocr_with_rapidocr(images, out_md, source=file_path.name)


def _djvu_page_count(file_path):
    """Page count via djvused -e n; 0 when unavailable. (djvutxt has no --pagecount.)"""
    if shutil.which("djvused"):
        r = subprocess.run(["djvused", str(file_path), "-e", "n"],
                           capture_output=True, text=True, timeout=30, env=_build_env())
        if r.returncode == 0 and r.stdout.strip().isdigit():
            return int(r.stdout.strip())
    return 0


def _handle_djvu(file_path, out_md):
    np = _djvu_page_count(file_path)
    if np <= 0:
        raise ValueError("Could not determine DjVu page count")
    if np > MAX_PAGES:
        raise ValueError(f"DjVu has {np} pages; limit is {MAX_PAGES} (MARK_DAWN_MAX_PAGES)")
    print("DjVu input. Trying native text extraction...")
    if shutil.which("djvutxt"):
        r = subprocess.run(["djvutxt", str(file_path)], capture_output=True,
                           text=True, timeout=120, env=_build_env())
        if r.returncode == 0 and r.stdout.strip():
            _atomic_write(out_md, r.stdout, source=file_path.name,
                          page_count=np)
            print(f"OK: {out_md.name} (native DjVu text)")
            return
    if shutil.which("ddjvu"):
        print("  No native text, rendering pages via ddjvu...")
        with tempfile.TemporaryDirectory() as td:
            pdf_path = Path(td) / "out.pdf"
            images = []
            for i in range(np):
                ppm = Path(td) / f"p{i:04d}.ppm"
                subprocess.run(["ddjvu", "-format=ppm", "-page", str(i + 1),
                                str(file_path), str(ppm)],
                               capture_output=True, timeout=120, check=True,
                               env=_build_env())
                if not ppm.exists():
                    raise RuntimeError(f"DjVu render produced no image for page {i + 1}")
                img = PImage.open(str(ppm))
                w, h = img.size
                if w > MAX_DIM or h > MAX_DIM:
                    s = min(MAX_DIM / w, MAX_DIM / h)
                    img = img.resize((int(w * s), int(h * s)), PImage.LANCZOS)
                img.info["dpi"] = (200, 200)
                # Materialise pixels before the source PPM is unlinked (PIL is
                # lazy; otherwise save() may read from a deleted file).
                img.load()
                images.append(img)
                ppm.unlink()
            if images:
                print(f"  Rendered {len(images)} page(s) via ddjvu")
                _ocr_with_rapidocr(images, out_md, source=file_path.name)
                return
    print("  DjVu support requires djvulibre-bin (djvutxt + ddjvu + djvused)", file=sys.stderr)
    sys.exit(1)


def _handle_image(file_path, out_md):
    print(f"Image input ({file_path.suffix}). Converting via OCR...")
    try:
        img = PImage.open(str(file_path)).convert("RGB")
    except Exception as e:
        print(f"Cannot open image: {e}", file=sys.stderr)
        sys.exit(1)

    _ocr_with_rapidocr([img], out_md, source=file_path.name)


def _handle_doc(file_path, out_md):
    """Office docs via markitdown."""
    print(f"Document input ({file_path.suffix}). Converting via markitdown...")
    r = subprocess.run(["markitdown", str(file_path)],
                       capture_output=True, text=True, timeout=120, env=_build_env())
    if r.returncode == 0 and r.stdout.strip():
        _atomic_write(out_md, r.stdout, source=file_path.name)
        print(f"OK: {out_md.name}")
    else:
        print(f"markitdown failed (exit {r.returncode})", file=sys.stderr)
        sys.exit(1)




def _check_input(file_path, ext):
    """Input hygiene: size cap + magic bytes. Returns (ok, message)."""
    max_mb = int(os.environ.get("MARK_DAWN_MAX_INPUT_MB", "200"))
    try:
        size = file_path.stat().st_size
    except OSError as e:
        return False, "cannot stat input: %s" % e
    if size > max_mb * 1024 * 1024:
        return False, "input too large: %d bytes > %d MB (MARK_DAWN_MAX_INPUT_MB)" % (size, max_mb)
    try:
        with file_path.open("rb") as source:
            head = source.read(8)
    except OSError as e:
        return False, "cannot read input: %s" % e
    if ext == ".pdf" and not head.startswith(b"%PDF"):
        return False, "not a PDF (bad magic bytes)"
    if ext == ".djvu" and not head.startswith(b"AT&TFORM"):
        return False, "not a DjVu (bad magic bytes)"
    return True, ""


def _fingerprint(path, max_bytes=None):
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


def _snapshot_input(file_path, snapshot, limit):
    """Copy and hash the same descriptor, enforcing the cap as the file grows.

    The descriptor is opened with O_NOFOLLOW where the platform provides it:
    a symlink swapped into the inbox between validation and open is refused
    instead of being widened to its target.
    """
    digest = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(file_path, flags)
    except OSError as e:
        if getattr(errno, "ELOOP", None) is not None and e.errno == errno.ELOOP:
            raise ValueError("refusing symlinked input") from e
        raise
    with os.fdopen(fd, "rb") as source, snapshot.open("xb") as target:
        before = os.fstat(source.fileno())
        if before.st_size > limit:
            raise ValueError("input too large")
        total = 0
        while chunk := source.read(min(1024 * 1024, max(1, limit - total + 1))):
            total += len(chunk)
            if total > limit:
                raise ValueError("input too large")
            digest.update(chunk)
            target.write(chunk)
        after = os.fstat(source.fileno())
    identity = lambda st: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    if identity(before) != identity(after) or identity(after) != identity(file_path.stat()):
        raise RuntimeError("source changed during snapshot")
    return identity(after), digest.hexdigest()


def main():
    if "--json-result" in sys.argv[1:]:
        output = sys.stdout
        with redirect_stdout(sys.stderr):
            return _main(json_output=output)
    return _main()


def _main(json_output=None):
    if len(sys.argv) < 2:
        print("Usage: convert_pdf.py FILE [--docx]", file=sys.stderr)
        sys.exit(1)

    args = sys.argv[1:]
    want_docx = "--docx" in args
    langs_override = None
    positional = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--docx", "--json-result"):
            i += 1
            continue
        if a == "--langs":
            if i + 1 >= len(args):
                print("Usage: convert_pdf.py FILE [--docx] [--langs LANGS]", file=sys.stderr)
                sys.exit(1)
            langs_override = args[i + 1]
            i += 2
            continue
        if a.startswith("--langs="):
            langs_override = a.split("=", 1)[1]
            i += 1
            continue
        positional.append(a)
        i += 1

    if not positional:
        print("Usage: convert_pdf.py FILE [--docx] [--langs LANGS]", file=sys.stderr)
        sys.exit(1)
    file_path = Path(positional[0])

    if langs_override:
        global OCRLANGS
        OCRLANGS = langs_override

    if not file_path.exists():
        print(f"File not found: {file_path}", file=sys.stderr)
        sys.exit(1)

    ext = file_path.suffix.lower()

    lock = _acquire_lock(file_path)
    if lock is None:
        print(f"BUSY: another conversion for '{file_path.stem}' is running", file=sys.stderr)
        sys.exit(2)

    try:
        limit = int(os.environ.get("MARK_DAWN_MAX_INPUT_MB", "200")) * 1024 * 1024
        with tempfile.TemporaryDirectory(prefix=".mark-dawn-", dir=OUT_DIR) as staging:
            staged = Path(staging) / f"{file_path.stem}.md"
            snapshot_dir = Path(staging) / "input"
            snapshot_dir.mkdir()
            snapshot = snapshot_dir / file_path.name
            before = _snapshot_input(file_path, snapshot, limit)
            ok, msg = _check_input(snapshot, ext)
            if not ok:
                raise ValueError(msg)
            _load_plugins()
            handler = HANDLERS.get(ext)
            if handler is None:
                print(f"Unsupported format: {ext}", file=sys.stderr)
                sys.exit(1)
            handler.convert(snapshot, staged)
            if not staged.is_file() or not staged.read_text(encoding="utf-8").strip():
                raise ValueError("Conversion produced no text")

            if want_docx:
                _md_to_docx(staged)
                if not staged.with_suffix(".docx").is_file():
                    raise ValueError("DOCX conversion produced no output")

            # Hard-link publication is atomic and refuses to replace existing files.
            for index in range(10000):
                suffix = f" ({index})" if index else ""
                out_md = OUT_DIR / f"{file_path.stem}{suffix}.md"
                if os.path.lexists(out_md) or (want_docx and os.path.lexists(out_md.with_suffix(".docx"))):
                    continue
                if _fingerprint(file_path, limit) != before:
                    raise RuntimeError("source changed during conversion")
                try:
                    os.link(staged, out_md)
                    if want_docx:
                        # A racing DOCX writer makes this conversion fail, never overwrite.
                        os.link(staged.with_suffix(".docx"), out_md.with_suffix(".docx"))
                    break
                except FileExistsError:
                    if os.path.lexists(out_md) and os.path.samefile(staged, out_md):
                        raise RuntimeError(f"DOCX publication collided; Markdown retained at {out_md}")
                    continue
            else:
                raise RuntimeError("Could not allocate output name")
            raw = staged.with_name(staged.name + ".raw")
            if raw.is_file():
                try:
                    os.link(raw, out_md.with_name(out_md.name + ".raw"))
                except OSError as e:
                    print(f"Could not publish raw sidecar for {out_md.name}: {e}", file=sys.stderr)

        if json_output is not None:
            print(json.dumps({"output": out_md.name}, ensure_ascii=True), file=json_output)
        else:
            print(f"OK: {out_md.name}")
        sys.exit(0)
    except subprocess.TimeoutExpired:
        print("Timeout: operation took too long", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Fatal error: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        _release_lock(lock)


if __name__ == "__main__":
    main()
