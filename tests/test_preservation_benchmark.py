"""Hand-authored preservation oracle; never regenerate expectations from output.

Run: python -m unittest discover -s tests -p test_preservation_benchmark.py -v
The PDF case needs the real converter dependencies; no OCR is implied.
"""
import importlib
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import mdclean

try:
    from markdown_it import MarkdownIt
except ImportError:
    MarkdownIt = None

FIXTURE = Path(__file__).with_name('ground_truth_preservation.md')
FENCE = '<!-- page 99 -->\nvalue = "Ａ|Б"\nprint(value)  # 42\n```\n'
# These are the intended Markdown semantics, independently transcribed from
# the source fixture. The input's final page-number paragraphs are folios.
EXPECTED = {
    # The cleaner is conservative: a standalone line matching the page number
    # is retained (de-noising is opt-in), so folios appear in the oracle too.
    1: [('heading', 'Field notes'),
        ('paragraph', 'The station recorded 2024 samples across three winter mornings.'),
        ('paragraph', 'The value 42 is a measurement, not a page number.'),
        ('paragraph', '1')],
    2: [('heading', 'Languages'),
        ('paragraph', 'Русский текст: температура −12,5 °C.'),
        ('paragraph', 'Français : l’eau coûte 3,50 €.'),
        ('paragraph', '日本語の文章：観測値は７です。'),
        ('paragraph', '2')],
    3: [('heading', 'Program'), ('paragraph', 'Keep this program exactly as written.'),
        ('fence', ('python', FENCE)),
        ('paragraph', '3')],
    4: [('heading', 'Results'),
        ('paragraph', 'The next table associates each sample with its value.'),
        ('table', ((('Sample', 'Value', 'Note'), ('A|B', '12.50', 'café'),
                    ('C', '-3', 'контроль')),
                   ('text-align:left', 'text-align:right', 'text-align:center'))),
        ('paragraph', '4')],
}


def _inline(token):
    # Markdown inline parsing resolves escaped pipes and soft line breaks.
    return ''.join(' ' if child.type in ('softbreak', 'hardbreak') else child.content
                   for child in token.children or [])


def pages_as_blocks(text):
    """Use a Markdown parser, not the cleaner's page/table/fence helpers."""
    if MarkdownIt is None:
        raise RuntimeError('markdown-it-py required')
    tokens = MarkdownIt('commonmark').enable('table').parse(text)
    pages = {}
    current = None
    table = None
    row = None
    alignment = []
    for i, token in enumerate(tokens):
        if token.type == 'html_block':
            match = re.fullmatch(r'\s*<!-- page (\d+) -->\s*', token.content)
            if match:
                current = int(match.group(1))
                if current in pages:
                    raise AssertionError(f'duplicate page marker {current}')
                pages[current] = []
        elif token.type == 'table_open':
            table = []
            alignment = []
        elif token.type == 'tr_open' and table is not None:
            row = []
        elif token.type == 'th_open' and table is not None:
            alignment.append(token.attrGet('style'))
        elif token.type == 'tr_close' and table is not None:
            assert row is not None
            table.append(tuple(row))
        elif token.type == 'table_close':
            if current is None:
                raise AssertionError('table before first page')
            assert table is not None
            pages[current].append(('table', (tuple(table), tuple(alignment))))
            table = None
        elif token.type == 'inline':
            parent = tokens[i - 1].type
            value = _inline(token)
            if table is not None and parent in ('th_open', 'td_open'):
                assert row is not None
                row.append(value)
            elif parent in ('heading_open', 'paragraph_open'):
                if current is None:
                    raise AssertionError(f'content before first page: {value!r}')
                pages[current].append(('heading' if parent == 'heading_open' else 'paragraph', value))
        elif token.type == 'fence':
            if current is None:
                raise AssertionError('fence before first page')
            pages[current].append(('fence', (token.info, token.content)))
    return pages


@unittest.skipUnless(MarkdownIt, 'markdown-it-py required for independent semantic parser')
class TestHandAuthoredPreservation(unittest.TestCase):
    def test_source_fixture_and_cleaned_pages_match_oracle(self):
        source = FIXTURE.read_text(encoding='utf-8')
        source_pages = pages_as_blocks(source)
        self.assertEqual(list(source_pages), list(EXPECTED), 'fixture page boundaries')
        for page, expected in EXPECTED.items():
            with self.subTest(stage='fixture', page=page):
                self.assertEqual(source_pages[page], expected + [('paragraph', str(page))])

        actual = pages_as_blocks(mdclean.clean(source))
        self.assertEqual(list(actual), list(EXPECTED), 'cleaned page boundaries')
        for page, expected in EXPECTED.items():
            with self.subTest(stage='cleaned', page=page):
                self.assertEqual(actual[page], expected)

    def test_oracle_detects_preservation_mutations(self):
        source = FIXTURE.read_text(encoding='utf-8')
        changes = (
            (1, '2024', '2025'),
            (1, 'three winter mornings.\n\nThe value', 'three winter mornings.\nThe value'),
            (2, 'Русский текст', 'Текст'),
            (3, 'print(value)  # 42', 'print(value)  # 24'),
            (4, 'A\\|B', 'A-B'),
            (4, '| :--- | ---: | :---: |', '| :--- | :--- | :---: |'),
        )
        for page, before, after in changes:
            with self.subTest(page=page, mutation=before):
                self.assertIn(before, source)
                mutated = mdclean.clean(source.replace(before, after, 1))
                self.assertNotEqual(pages_as_blocks(mutated)[page], EXPECTED[page])


# A PDF is built from literal source strings, not from converter output.
# Distinct per-page numbers make page loss, duplication and migration visible.
PDF_PAGES = (
    ('Atlas page one contains the identifier 2024 and the measurement 42.',
     'The blue station recorded a stable reading during the first observation.'),
    ('Boreal page two contains the identifier 1937 and the measurement 17.',
     'The green station recorded a different reading during the second observation.'),
    ('Copper page three contains the identifier 2051 and the measurement 99.',
     'The red station recorded the final reading during the third observation.'),
)


def _real_pdf_dependencies():
    try:
        importlib.import_module('fitz')
        importlib.import_module('pymupdf4llm')
        importlib.import_module('PIL')
    except ImportError:
        return False
    return True


@unittest.skipUnless(MarkdownIt, 'markdown-it-py required for independent semantic parser')
@unittest.skipUnless(_real_pdf_dependencies(), 'real PDF conversion dependencies unavailable')
class TestDigitalPdfPreservation(unittest.TestCase):
    def test_digital_pdf_each_page(self):
        import fitz
        with tempfile.TemporaryDirectory(prefix='mark-dawn-benchmark-') as tmp:
            root = Path(tmp)
            pdf, output = root / 'source.pdf', root / 'output.md'
            doc = fitz.open()
            for lines in PDF_PAGES:
                page = doc.new_page()
                for index, line in enumerate(lines):
                    page.insert_text((72, 90 + index * 36), line, fontsize=11)
            doc.save(str(pdf))
            doc.close()
            # Independently validate the text layer before testing extraction.
            with fitz.open(str(pdf)) as source:
                self.assertEqual(len(source), len(PDF_PAGES))
                for number, lines in enumerate(PDF_PAGES, 1):
                    with self.subTest(stage='source text layer', page=number):
                        text = source[number - 1].get_text()
                        for line in lines:
                            self.assertIn(line, text)
            env = os.environ.copy()
            env.update(MARK_DAWN_OUT_DIR=str(root / 'out'),
                       MARK_DAWN_FAILED_DIR=str(root / 'failed'),
                       MARK_DAWN_LLM_CLEANUP='0', MARK_DAWN_KEEP_RAW='0')
            runner = ('import sys; from pathlib import Path; import convert_pdf; '
                      'convert_pdf._handle_pdf(Path(sys.argv[1]), Path(sys.argv[2]))')
            result = subprocess.run([sys.executable, '-c', runner, str(pdf), str(output)],
                                    cwd=ROOT, env=env, text=True, capture_output=True,
                                    timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + '\n' + result.stderr)
            text = output.read_text(encoding='utf-8')
            self.assertRegex(text, r'(?m)^pages: 3$')
            # Frontmatter is not a page and is excluded from semantic parsing.
            text = re.sub(r'\A---\n.*?\n---\n', '', text, count=1, flags=re.S)
            actual = pages_as_blocks(text)
            self.assertEqual(list(actual), [1, 2, 3], 'PDF page markers/order')
            for number, lines in enumerate(PDF_PAGES, 1):
                with self.subTest(stage='converted PDF', page=number):
                    paragraphs = [value for kind, value in actual[number] if kind == 'paragraph']
                    self.assertEqual(paragraphs, list(lines))


if __name__ == '__main__':
    unittest.main()
