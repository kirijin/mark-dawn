"""Regression tests for Markdown-to-DOCX content preservation."""
import base64
import sys
from pathlib import Path

import pytest
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import docx_styler


def convert(tmp_path, text):
    path = tmp_path / 'result.docx'
    docx_styler.markdown_to_docx(text, path)
    return Document(path)


def test_frontmatter_and_page_markers_are_not_rendered(tmp_path):
    doc = convert(tmp_path, '---\ntitle: Secret metadata\npages: 2\n---\n\n'
                  '<!-- page 1 -->\n\n# Real title\n\nVisible text\n'
                  '<!-- page 2 -->\nMore text\n')
    text = '\n'.join(p.text for p in doc.paragraphs)
    assert 'Secret metadata' not in text
    assert '<!-- page' not in text
    assert 'Real title' in text and 'Visible text' in text and 'More text' in text
    assert '—' not in text


def test_frontmatter_crlf_and_end_of_file(tmp_path):
    doc = convert(tmp_path, '---\r\ntitle: Metadata\r\n---')
    assert not doc.paragraphs


def test_user_content_and_fenced_markers_are_preserved(tmp_path):
    text = ('Intro\n\n---\n\nkey: Value in body\n\n'
            '<!-- page is discussed here -->\n\n'
            '```\n<!-- page 3 -->\n---\ntitle: code\n---\n```\n')
    doc = convert(tmp_path, text)
    rendered = '\n'.join(p.text for p in doc.paragraphs)
    for expected in ('Intro', '—' * 20, 'key: Value in body',
                     '<!-- page is discussed here -->', '<!-- page 3 -->',
                     'title: code'):
        assert expected in rendered


@pytest.mark.parametrize('text', [
    '---\nordinary text\n---\nBody',
    '---\ntitle: unfinished\nBody',
    '---\nordinary text\ntitle: still body\n---\nBody',
    '---\n```\ntitle: fenced code\n---\n```\nBody',
])
def test_ambiguous_or_unclosed_opening_rule_is_preserved(tmp_path, text):
    doc = convert(tmp_path, text)
    rendered = '\n'.join(p.text for p in doc.paragraphs)
    assert '—' * 20 in rendered
    assert 'Body' in rendered
    assert text.splitlines()[1] in rendered or 'fenced code' in rendered


def test_page_comment_is_skipped_without_frontmatter(tmp_path):
    doc = convert(tmp_path, 'Before\n<!-- page 12 -->\nAfter')
    assert [p.text for p in doc.paragraphs] == ['Before', 'After']


def test_invalid_pipe_table_lines_are_not_silently_discarded(tmp_path):
    doc = convert(tmp_path, '| --- |\n| :-- |\nAfter')
    assert [p.text for p in doc.paragraphs] == ['| --- |', '| :-- |', 'After']


def test_single_column_header_only_table_is_retained(tmp_path):
    doc = convert(tmp_path, '| Name |\n| --- |\n')
    assert len(doc.tables) == 1
    assert [[cell.text for cell in row.cells] for row in doc.tables[0].rows] == [['Name']]


def test_separator_like_cell_content_is_not_dropped(tmp_path):
    doc = convert(tmp_path, '| --- | Value |\n| --- | --- |\n| --- | 2 |')
    assert [[cell.text for cell in row.cells] for row in doc.tables[0].rows] == [
        ['---', 'Value'], ['---', '2']]


def test_unclosed_fence_keeps_code(tmp_path):
    doc = convert(tmp_path, 'Before\n```python\nsecret = 42\n')
    assert 'secret = 42' in [p.text for p in doc.paragraphs]


def test_shorter_fence_does_not_close_code(tmp_path):
    doc = convert(tmp_path, '````text\nfirst\n```\n<!-- page 99 -->\n````\n')
    assert '<!-- page 99 -->' in [p.text for p in doc.paragraphs]


def test_escaped_pipe_and_separator_like_data_survive(tmp_path):
    doc = convert(tmp_path, '| A | B |\n| --- | --- |\n| a\\|b | 7 |\n| - | --- |')
    assert [[cell.text for cell in row.cells] for row in doc.tables[0].rows] == [
        ['A', 'B'], ['a|b', '7'], ['-', '---']]


def test_header_only_table_is_retained(tmp_path):
    doc = convert(tmp_path, '| Name | Value |\n| --- | --- |\n\nAfter table')
    assert len(doc.tables) == 1
    assert [[cell.text for cell in row.cells] for row in doc.tables[0].rows] == [
        ['Name', 'Value']]
    assert any(p.text == 'After table' for p in doc.paragraphs)


def test_relative_image_still_resolves_from_working_directory(tmp_path, monkeypatch):
    png = base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+'
        'l8xkAAAAASUVORK5CYII=')
    (tmp_path / 'figure.png').write_bytes(png)
    monkeypatch.chdir(tmp_path)
    doc = convert(tmp_path, '![A figure](figure.png)\n\n![Missing](missing.png)')
    assert len(doc.inline_shapes) == 1
    assert any(p.text == '[image: Missing]' for p in doc.paragraphs)
