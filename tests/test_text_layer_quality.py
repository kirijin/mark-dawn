#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 kirijin <avel.ronin@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Text-layer quality gate (scan+OCR PDFs with a broken hidden layer).

Regression tests for _text_layer_trustworthy: a scanned-then-OCR'd PDF with
a broken hidden layer ("M uham m ad") must fall back to OCR, while healthy
digital text stays on the pymupdf4llm path. Skipped when PyMuPDF is absent.
"""
import os
import tempfile

import pytest

fitz = pytest.importorskip("fitz")

from convert_pdf import _text_layer_trustworthy  # noqa: E402

WIDTH, HEIGHT = 612, 792


def _add_text_page(doc, words, broken=False):
    """One page of text; broken=True inserts per-letter spaces in long words."""
    page = doc.new_page(width=WIDTH, height=HEIGHT)
    if broken:
        rendered = " ".join(
            " ".join(w) if len(w) > 4 else w for w in words
        )
    else:
        rendered = " ".join(words)
    y = 60
    for start in range(0, len(rendered), 90):
        page.insert_text((60, y), rendered[start:start + 90], fontsize=11)
        y += 16


def _add_scan_image_page(doc):
    """A page whose single image covers most of it — the scan fingerprint."""
    page = doc.new_page(width=WIDTH, height=HEIGHT)
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 400, 500), False)
    page.insert_image(page.rect, pixmap=pix)


def _write(doc):
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    doc.save(path)
    doc.close()
    return path


WORDS = (
    "scholars documented narrations transmission authentication carefully "
    "generations examining every narrator methodology established integrity "
) * 8


def test_healthy_digital_layer_trusted():
    doc = fitz.open()
    for _ in range(6):
        _add_text_page(doc, WORDS.split(), broken=False)
    path = _write(doc)
    try:
        assert _text_layer_trustworthy(path) is True
    finally:
        os.unlink(path)


def test_broken_scan_layer_distrusted():
    """Real scan+OCR fingerprint: broken text layer AND full-page image on
    the SAME page (the OCR'd-scan shape)."""
    doc = fitz.open()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 400, 500), False)
    for _ in range(6):
        page = doc.new_page(width=WIDTH, height=HEIGHT)
        page.insert_image(page.rect, pixmap=pix)
        rendered = " ".join(
            " ".join(w) if len(w) > 4 else w for w in WORDS.split()
        )
        y = 60
        for start in range(0, len(rendered), 90):
            page.insert_text((60, y), rendered[start:start + 90], fontsize=11)
            y += 16
    path = _write(doc)
    try:
        assert _text_layer_trustworthy(path) is False
    finally:
        os.unlink(path)


def test_sparse_text_defers_to_ratio_gate():
    """Too little text to judge: the gate must not reroute on a hunch."""
    doc = fitz.open()
    page = doc.new_page(width=WIDTH, height=HEIGHT)
    page.insert_text((60, 60), "Brief note.", fontsize=11)
    path = _write(doc)
    try:
        assert _text_layer_trustworthy(path) is True
    finally:
        os.unlink(path)


def test_broken_text_without_scan_fingerprint_stays_digital():
    """Broken-looking text on pages WITHOUT dominant images: trust the layer
    (born-digital documents with terse or formula-heavy text must never be
    rerouted by the gate alone)."""
    doc = fitz.open()
    for _ in range(6):
        _add_text_page(doc, WORDS.split(), broken=True)
    path = _write(doc)
    try:
        assert _text_layer_trustworthy(path) is True
    finally:
        os.unlink(path)
