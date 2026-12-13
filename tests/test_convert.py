#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 kirijin <avel.ronin@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for convert_pdf.py — dispatch logic, OCR, format routing."""
import sys, os, subprocess
from pathlib import Path
from unittest import mock

import pytest

# Isolate test paths regardless of container image defaults.
from tempfile import TemporaryDirectory
_sandbox = TemporaryDirectory(prefix='mark-dawn-unit-')
_test_root = Path(_sandbox.name)
_test_out = _test_root / 'out'
_test_failed = _test_root / 'failed'
_test_out.mkdir()
_test_failed.mkdir()
_old_out = os.environ.get('MARK_DAWN_OUT_DIR')
_old_failed = os.environ.get('MARK_DAWN_FAILED_DIR')
os.environ['MARK_DAWN_OUT_DIR'] = str(_test_out)
os.environ['MARK_DAWN_FAILED_DIR'] = str(_test_failed)

# Save real modules before overwriting, so we can restore them for other test files.
_real_fitz = sys.modules.get("fitz")
_real_pymu = sys.modules.get("pymupdf4llm")
_real_pil = sys.modules.get("PIL")
_real_docx_styler = sys.modules.get("docx_styler")

_fake_fitz   = mock.MagicMock()
_fake_pymu   = mock.MagicMock()
_fake_pil    = mock.MagicMock()
sys.modules["fitz"]         = _fake_fitz
sys.modules["pymupdf4llm"]  = _fake_pymu
sys.modules["PIL"]          = _fake_pil
sys.modules["docx_styler"]  = mock.MagicMock()
try:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'convert_pdf_unit', Path(__file__).resolve().parent.parent / 'convert_pdf.py')
    assert spec is not None and spec.loader is not None
    convert_pdf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(convert_pdf)
finally:
    for key, value in (('MARK_DAWN_OUT_DIR', _old_out), ('MARK_DAWN_FAILED_DIR', _old_failed)):
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    if _real_docx_styler is not None:
        sys.modules["docx_styler"] = _real_docx_styler
    else:
        sys.modules.pop("docx_styler", None)

convert_pdf.fitz        = _fake_fitz
convert_pdf.pymupdf4llm = _fake_pymu

# Restore real modules so other test files get them.
for _name, _real in (("fitz", _real_fitz), ("pymupdf4llm", _real_pymu),
                     ("PIL", _real_pil), ("docx_styler", _real_docx_styler)):
    if _real is not None:
        sys.modules[_name] = _real
    else:
        sys.modules.pop(_name, None)


# ---------------------------------------------------------------------------
#  Fixtures
# ---------------------------------------------------------------------------

class _MockPixmap:
    """Minimal stand-in for fitz.Pixmap used by _handle_pdf."""
    def __init__(self, width=1654, height=2339):
        self.width = width
        self.height = height
        self.samples = b"\x00" * (width * height * 3)


class _MockPage:
    """A fitz.Page that returns predictable get_text() and get_pixmap()."""
    def __init__(self, text="", rect_width=595, rect_height=842):
        self._text = text
        self._rect = mock.MagicMock(width=rect_width, height=rect_height)

    def get_text(self):
        return self._text

    def get_pixmap(self, matrix=None):
        return _MockPixmap()

    @property
    def rect(self):
        return self._rect


class _MockDocument:
    """A fitz.Document that holds _MockPage instances."""
    def __init__(self, pages=None):
        self.pages = pages or []
        self.closed = False

    def __len__(self):
        return len(self.pages)

    def __getitem__(self, i):
        return self.pages[i]

    def __iter__(self):
        return iter(self.pages)

    def close(self):
        self.closed = True

    def new_page(self, width=None, height=None):
        p = mock.MagicMock()
        p.insert_image = mock.MagicMock()
        return p

    @staticmethod
    def save(*args, **kwargs):
        pass


@pytest.fixture
def fitz_mocks():
    """Patch convert_pdf.fitz with controllable _MockDocument instances.

    Returns a dict with 'src_doc' (for the input-side call) and 'open_'
    (the patched function) so tests can customise behaviour.
    """
    src_pages = [_MockPage(text="hello " * 50)]  # avg ~250 chars/page → digital
    src_doc = _MockDocument(src_pages)
    out_doc = _MockDocument()  # empty output doc for scanned path

    def _open(path=None):
        return out_doc if path is None else src_doc

    with mock.patch.object(convert_pdf, "fitz") as ftz:
        ftz.Matrix.return_value = mock.MagicMock()
        ftz.open.side_effect = _open
        yield {"src_doc": src_doc, "out_doc": out_doc, "open_": ftz.open}


# ---------------------------------------------------------------------------
#  _pdf_text_ratio
# ---------------------------------------------------------------------------

class TestPdfTextRatio:
    def test_digital(self, fitz_mocks):
        fitz_mocks["src_doc"].pages = [_MockPage(text="A" * 300)]
        avg, n = convert_pdf._pdf_text_ratio(Path("/tmp/dummy.pdf"))
        assert avg > 100
        assert n == 1

    def test_scanned(self, fitz_mocks):
        fitz_mocks["src_doc"].pages = [_MockPage(text="")]
        avg, n = convert_pdf._pdf_text_ratio(Path("/tmp/dummy.pdf"))
        assert avg == 0
        assert n == 1

    def test_empty_doc(self, fitz_mocks):
        fitz_mocks["src_doc"].pages = []
        avg, n = convert_pdf._pdf_text_ratio(Path("/tmp/dummy.pdf"))
        assert avg == 0
        assert n == 0


def _body(text):
    """Strip YAML frontmatter so assertions target converted content."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + 5:]
    return text


# ---------------------------------------------------------------------------
#  _handle_pdf  — dispatch to digital vs scanned vs empty
# ---------------------------------------------------------------------------

class TestHandlePdf:

    def test_digital_path(self, fitz_mocks):
        """avg > 100 → pymupdf4llm.to_markdown directly."""
        fitz_mocks["src_doc"].pages = [_MockPage(text="hello " * 100)]
        out = Path(_test_out / "digital_readme.md")

        with mock.patch.object(convert_pdf.pymupdf4llm, "to_markdown",
                                return_value="# Digital") as to_md:
            convert_pdf._handle_pdf(Path("/tmp/dummy.pdf"), out)

            assert to_md.called
            assert _body(out.read_text()).strip() == "# Digital"
            out.unlink(missing_ok=True)

    def test_scanned_path(self, fitz_mocks):
        """avg <= 100 → render pages, call RapidOCR."""
        fitz_mocks["src_doc"].pages = [
            _MockPage(text=""),
            _MockPage(text=""),
        ]
        # Rendering produces 2 pages
        out_doc = _MockDocument([mock.MagicMock(), mock.MagicMock()])
        fitz_mocks["open_"].side_effect = lambda path=None: out_doc if path is None else fitz_mocks["src_doc"]

        out = Path(_test_out / "scanned_out.md")

        with mock.patch.object(convert_pdf, "_ocr_with_rapidocr") as ocr:
            convert_pdf._handle_pdf(Path("/tmp/dummy.pdf"), out)

        assert ocr.called

    def test_empty_pdf_exits(self, fitz_mocks):
        """An empty (zero-page) PDF is rejected with exit code 1 instead of
        being fed to RapidOCR."""
        fitz_mocks["src_doc"].pages = []  # n = 0
        out = Path(_test_out / "empty.md")
        with pytest.raises(SystemExit) as exc:
            convert_pdf._handle_pdf(Path("/tmp/dummy.pdf"), out)
        assert exc.value.code == 1


# ---------------------------------------------------------------------------
#  _handle_djvu
# ---------------------------------------------------------------------------

class TestHandleDjVu:

    def test_native_text(self):
        """djvutxt produces text → written as md."""
        out = Path(_test_out / "djvu_native.md")
        with (
            mock.patch.object(convert_pdf.shutil, "which", return_value="/usr/bin/djvutxt"),
            mock.patch.object(convert_pdf, "_djvu_page_count", return_value=1),
            mock.patch.object(convert_pdf.subprocess, "run") as run,
        ):
            run.return_value = mock.MagicMock(returncode=0, stdout="Native text\n")
            convert_pdf._handle_djvu(Path("/tmp/doc.djvu"), out)

        assert _body(out.read_text()).strip() == "Native text"
        out.unlink(missing_ok=True)

    def test_ddjvu_render(self):
        """djvutxt available but empty → falls through to ddjvu."""
        out = Path(_test_out / "djvu_render.md")
        with (
            mock.patch.object(convert_pdf.shutil, "which",
                              side_effect=lambda x: f"/usr/bin/{x}"),
            mock.patch.object(convert_pdf, "subprocess") as sp,
            mock.patch.object(convert_pdf, "PImage") as pil,
            mock.patch.object(convert_pdf, "_ocr_with_rapidocr") as ocr,
            mock.patch.object(convert_pdf.Path, "exists", return_value=True),
            mock.patch.object(convert_pdf.Path, "unlink", return_value=None),
        ):
            sp.run.side_effect = [
                mock.MagicMock(returncode=0, stdout="1"),       # djvused pagecount
                mock.MagicMock(returncode=0, stdout=""),       # djvutxt (empty)
                mock.MagicMock(returncode=0, stdout=""),         # ddjvu
            ]
            pil_img = mock.MagicMock()
            pil_img.size = (800, 1000)
            pil.open.return_value = pil_img

            convert_pdf._handle_djvu(Path("/tmp/doc.djvu"), out)

        # Should have called ddjvu and then _ocr_pdf
        ddjvu_call = sp.run.call_args_list[2].args[0]
        assert "ddjvu" in ddjvu_call[0]
        assert ocr.called

    def test_no_tools_exits(self):
        """A missing page counter fails before attempting extraction."""
        out = Path(_test_out / "djvu_notools.md")
        with (
            mock.patch.object(convert_pdf.shutil, "which", return_value=None),
            pytest.raises(ValueError, match="page count"),
        ):
            convert_pdf._handle_djvu(Path("/tmp/doc.djvu"), out)


# ---------------------------------------------------------------------------
#  _handle_image
# ---------------------------------------------------------------------------

class TestHandleImage:

    def test_creates_pdf_and_ocrs(self):
        out = Path(_test_out / "img_out.md")
        with (
            mock.patch.object(convert_pdf, "PImage") as pil,
            mock.patch.object(convert_pdf, "_ocr_with_rapidocr") as ocr,
        ):
            pil.open.return_value.convert.return_value = pil.open.return_value
            convert_pdf._handle_image(Path("/tmp/photo.jpg"), out)

        assert ocr.called


# ---------------------------------------------------------------------------
#  _handle_doc  (markitdown)
# ---------------------------------------------------------------------------

class TestHandleDoc:

    def test_success(self):
        out = Path(_test_out / "doc_out.md")
        with mock.patch.object(convert_pdf.subprocess, "run") as run:
            run.return_value = mock.MagicMock(returncode=0, stdout="# Converted\n")
            convert_pdf._handle_doc(Path("/tmp/report.docx"), out)

        assert _body(out.read_text()).strip() == "# Converted"
        out.unlink(missing_ok=True)

    def test_failure_exits(self):
        out = Path(_test_out / "doc_fail.md")
        with (
            mock.patch.object(convert_pdf.subprocess, "run") as run,
            pytest.raises(SystemExit) as exc,
        ):
            run.return_value = mock.MagicMock(returncode=1, stdout="")
            convert_pdf._handle_doc(Path("/tmp/broken.docx"), out)

        assert exc.value.code == 1


# ---------------------------------------------------------------------------
#  main() — dispatch routing, --docx, errors
# ---------------------------------------------------------------------------

class TestMain:

    _tests_dir = Path("/tmp/md-test-main")

    @classmethod
    def setup_class(cls):
        cls._tests_dir.mkdir(parents=True, exist_ok=True)
        for ext in [".pdf", ".djvu", ".jpg", ".png", ".tiff", ".webp",
                    ".docx", ".xlsx", ".pptx", ".html", ".csv", ".rtf"]:
            p = cls._tests_dir / f"doc{ext}"
            if ext == ".pdf":
                p.write_bytes(b"%PDF-1.4\n")
            elif ext == ".djvu":
                p.write_bytes(b"AT&TFORM\x00\x00\x00\x00DJVU")
            else:
                p.write_bytes(b"\x00")

    @mock.patch.object(convert_pdf, "_handle_pdf")
    def test_routes_pdf(self, h):
        with (
            mock.patch.object(sys, "argv",
                               ["convert_pdf.py", str(self._tests_dir / "doc.pdf")]),
            pytest.raises(SystemExit),
        ):
            convert_pdf.main()
        assert h.called

    @mock.patch.object(convert_pdf, "_handle_djvu")
    def test_routes_djvu(self, h):
        with (
            mock.patch.object(sys, "argv",
                               ["convert_pdf.py", str(self._tests_dir / "doc.djvu")]),
            pytest.raises(SystemExit),
        ):
            convert_pdf.main()
        assert h.called

    @mock.patch.object(convert_pdf, "_handle_image")
    def test_routes_image(self, h):
        for ext in [".jpg", ".png", ".tiff", ".webp"]:
            h.reset_mock()
            with (
                mock.patch.object(sys, "argv",
                                   ["convert_pdf.py",
                                    str(self._tests_dir / f"doc{ext}")]),
                pytest.raises(SystemExit),
            ):
                convert_pdf.main()
            assert h.called, f"{ext} not routed to _handle_image"

    @mock.patch.object(convert_pdf, "_handle_doc")
    def test_routes_doc(self, h):
        for ext in [".docx", ".xlsx", ".pptx", ".html", ".csv", ".rtf"]:
            h.reset_mock()
            with (
                mock.patch.object(sys, "argv",
                                   ["convert_pdf.py",
                                    str(self._tests_dir / f"doc{ext}")]),
                pytest.raises(SystemExit),
            ):
                convert_pdf.main()
            assert h.called, f"{ext} not routed to _handle_doc"

    def test_unsupported_format_exits(self):
        with (
            mock.patch.object(sys, "argv", ["convert_pdf.py", "/tmp/foo.bar"]),
            pytest.raises(SystemExit) as exc,
        ):
            convert_pdf.main()
        assert exc.value.code == 1

    def test_file_not_found_exits(self):
        with (
            mock.patch.object(sys, "argv", ["convert_pdf.py", "/tmp/nonexistent.pdf"]),
            pytest.raises(SystemExit) as exc,
        ):
            convert_pdf.main()
        assert exc.value.code == 1

    @mock.patch.object(convert_pdf, "_handle_pdf")
    @mock.patch.object(convert_pdf, "_md_to_docx")
    def test_docx_flag(self, md2d, h):
        h.side_effect = lambda _source, out: out.write_text('text', encoding='utf-8')
        with (
            mock.patch.object(sys, "argv",
                               [f"convert_pdf.py",
                                str(self._tests_dir / "doc.pdf"), "--docx"]),
            pytest.raises(SystemExit),
        ):
            convert_pdf.main()
        assert h.called
        assert md2d.called

    @mock.patch.object(convert_pdf, "_handle_pdf")
    def test_timeout_exits(self, h):
        h.side_effect = subprocess.TimeoutExpired(cmd="convert", timeout=10)
        with (
            mock.patch.object(sys, "argv", ["convert_pdf.py", "/tmp/doc.pdf"]),
            pytest.raises(SystemExit) as exc,
        ):
            convert_pdf.main()
        assert exc.value.code == 1

    def test_busy_exit2(self):
        """A live lock for the same input → exit 2 (retryable), never exit 0."""
        (self._tests_dir / "doc.pdf").write_bytes(b"%PDF-1.4\n")
        lock = convert_pdf._lock_path(self._tests_dir / "doc.pdf")
        lock.write_text(str(os.getpid()))
        try:
            with (
                mock.patch.object(sys, "argv",
                                  ["convert_pdf.py", str(self._tests_dir / "doc.pdf")]),
                pytest.raises(SystemExit) as exc,
            ):
                convert_pdf.main()
            assert exc.value.code == 2
        finally:
            lock.unlink(missing_ok=True)

class TestDeskewAndRtl:
    """Deskew (Indra-style) and RTL flip (Indra-style) helpers."""

    def test_estimate_skew_blank(self):
        import numpy as np
        from PIL import Image
        img = Image.new("L", (200, 100), 255)
        arr = np.array(img)
        assert convert_pdf._estimate_skew(arr) == 0.0

    def test_deskew_noop_small_angle(self):
        from PIL import Image
        img = Image.new("RGB", (200, 100), (255, 255, 255))
        out, angle = convert_pdf._deskew_pil(img)
        assert angle == 0.0
        assert out is img

    def test_deskew_detects_tilt(self):
        import numpy as np
        from PIL import Image
        import cv2
        img = Image.new("RGB", (400, 200), (255, 255, 255))
        arr = np.array(img)
        # draw horizontal lines then rotate 10 degrees
        for y in range(30, 170, 20):
            arr[y, 40:360] = [0, 0, 0]
        M = cv2.getRotationMatrix2D((200, 100), 10, 1.0)
        rotated = cv2.warpAffine(arr, M, (400, 200),
                                borderMode=cv2.BORDER_REPLICATE)
        tilted = Image.fromarray(rotated)
        _, angle = convert_pdf._deskew_pil(tilted)
        assert abs(angle) > 5.0

    def test_flip_rtl_self_inverse(self):
        text = "Hello مرحبا World 123"
        f1 = convert_pdf._flip_rtl(text)
        f2 = convert_pdf._flip_rtl(f1)
        assert f2 == text

    def test_flip_rtl_ltr_unchanged(self):
        text = "Hello World 123"
        assert convert_pdf._flip_rtl(text) == text

    def test_flip_rtl_has_rtl(self):
        assert convert_pdf._has_rtl("مرحبا") is True
        assert convert_pdf._has_rtl("Hello") is False

    def test_rtl_base(self):
        assert convert_pdf._rtl_base("مرحبا") is True
        assert convert_pdf._rtl_base("Hello") is False

    def test_xy_cut_two_columns(self):
        import numpy as np
        boxes = np.array([
            [50, 50, 100, 65],
            [250, 50, 320, 65],
            [50, 80, 110, 95],
            [250, 80, 310, 95],
        ], dtype=float)
        order = convert_pdf._xy_cut_order(boxes)
        assert order == [0, 2, 1, 3]

    def test_xy_cut_single(self):
        import numpy as np
        boxes = np.array([[10, 10, 50, 30]], dtype=float)
        assert convert_pdf._xy_cut_order(boxes) == [0]

    def test_detect_script_cjk(self):
        assert convert_pdf._detect_script("这是中文") == "cjk"

    def test_detect_script_rtl(self):
        assert convert_pdf._detect_script("مرحبا") == "rtl"

    def test_detect_script_latin(self):
        assert convert_pdf._detect_script("Hello World") == "latin"

    def test_format_by_script_cjk(self):
        assert convert_pdf._format_by_script("你 好 世 界", "cjk") == "你好世界"


class TestUniqueOutputName:
    def test_unique_output_name(self):
        """Collision-safe naming: report.md → report (1).md when taken."""
        existing = convert_pdf.OUT_DIR / "uniq.md"
        existing.write_text("old", encoding="utf-8")
        try:
            p = convert_pdf._unique_path(convert_pdf.OUT_DIR, "uniq.md")
            assert p.name == "uniq (1).md"
            assert not p.exists()
        finally:
            existing.unlink(missing_ok=True)
