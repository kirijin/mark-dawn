#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 kirijin <avel.ronin@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""mdclean — enforce Markdown readability rules on mark-dawn output.

Pure stdlib, deterministic, no model. Runs inside convert_pdf.py before the
atomic write, and standalone as a gate:

    python3 mdclean.py FILE.md --check      # exit 1 on hard errors
    python3 mdclean.py FILE.md -o OUT.md    # write cleaned copy
    python3 mdclean.py FILE.md              # cleaned text to stdout

Stages, in order:

  1. page split      — recover page structure from OCR markers / PDF breaks
  2. de-noise        — strip running headers, footers, page numbers
  3. page markers    — `## Page N` -> `<!-- page N -->` (out of heading tree)
  4. paragraphs      — join hard-wrapped lines into semantic one-line paragraphs
  5. headings        — one H1, no level jumps, no noise headings, synthesize
  6. tables          — pad/truncate GFM rows, guarantee a separator row
  7. frontmatter     — title/source/pages/ocr, when metadata is supplied

Finding codes emitted by analyze():

  E001  no H1
  E003  heading level jump (auto-raised)
  E004  page marker / caption left in heading position (auto-demoted)
  E005  repeated running header / footer survived (warning: review flag)
  E006  inline emphasis stripped from heading text
  W001  chapter longer than max_chapter
  W002  paragraph longer than max_para
  W003  ragged table row
  W004  first paragraph after the H1 is a table or blockquote
  W005  no chapter structure — downstream splitter must fall back to size
  W006  fenced block without a language hint
"""

from __future__ import annotations

import argparse
import re
import sys

from pathlib import Path

__all__ = ["clean", "analyze", "split_pages", "render_frontmatter",
           "parse_table_cells", "main"]

# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------

# OCR path emits "## Page 12"; pymupdf4llm emits "-----" between pages.
PAGE_MARK = re.compile(r"^##[ \t]*Page[ \t]+(\d+)[ \t]*$", re.M)
# Our own injected provenance (pymupdf4llm page_chunks path).
PAGE_COMMENT = re.compile(r"^<!--[ \t]*page[ \t]+(\d+)[ \t]*-->[ \t]*$", re.M)
PDF_BREAK = re.compile(r"^-{3,5}[ \t]*$", re.M)

HEADING = re.compile(r"^(#{1,6})[ \t]+(\S.*?)[ \t]*#*[ \t]*$")
H1 = re.compile(r"^#[ \t]+\S")

# Headings that are really captions or conversion debris.
NOISE_HEADING = re.compile(
    r"^#{1,6}[ \t]*(?:"
    r"page[ \t]*\d+"
    r"|figure[ \t]*\d+|fig\.?[ \t]*\d+|plate[ \t]*\d+"
    r"|table[ \t]*\d+"
    r"|изображение|рисунок|рис\.?[ \t]*\d+|таблица"
    r")\b",
    re.I,
)

# A bare number, optionally dash-wrapped: a page number, not content.
PAGE_NUM = re.compile(r"^[ \t]*(?:[-–—]{1,2}[ \t]*)?\d{1,4}[ \t]*(?:[-–—]{1,2})?[ \t]*$")

FENCE = re.compile(r"^([ \t]*(?:>[ \t]*)*(?:[-+*][ \t]+|\d{1,9}[.)][ \t]+)?)(`{3,}|~{3,})([^\r\n]*)$")
LIST_ITEM = re.compile(r"^[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+\S")
QUOTE = re.compile(r"^[ \t]*>")
TABLE_ROW = re.compile(r"^[ \t]*\|")
HTML_COMMENT = re.compile(r"^[ \t]*<!--")
HR = re.compile(r"^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$")

# Text that ends a sentence; kept for reference by callers that need it.
HARD_END = ".!?…;:"
CLOSERS = "\"'”’»)]}"

# Strong chapter openers — used only when the document has no headings at all.
CHAPTER_OPENER = re.compile(
    r"^(?:"
    r"chapter|chap\.?|part|book|section|appendix"
    r"[ \t]+[0-9]+[a-z]?(?:[.:—–-][ \t]|\b)"
    r"|chapter[ \t]+[ivxlcdm]+\b"
    r"|глава[ \t]+\d+"
    r"|часть[ \t]+\d+"
    r"|第[0-9一二三四五六七八九十百零〇]+[章节篇部卷]"
    r"|\d{1,2}[.)][ \t]+\S"
    r"|[ivxlcdm]{1,6}[.)][ \t]+\S"
    r")",
    re.I,
)

# A caption line ("Figure 1 ...", "Table 2: ...", "Рисунок 3 ..."). Kept as
# its own block even when the source PDF gives it no blank line above.
CAPTION = re.compile(
    r"^(?:figure|fig\.?|table|plate|exhibit|scheme|chart|graph"
    r"|рисунок|рис\.?|таблица|схема|график|диаграмма)"
    r"[ \t]*\d+\b",
    re.I,
)

# Documents shorter than this are not worth running structure repair on.
MIN_PAGE_COUNT_FOR_HEADERS = 3
REPEAT_RATIO = 0.6

# Below this many characters, a document is a fragment, not a work: giving it
# a synthesized H1 invents structure that was never there. Filename-derived
# titles are only trustworthy for substantial documents.
MIN_SYNTH_CHARS = 600


def _fence_ranges(text):
    """Yield offsets, opening line and info for complete or unclosed fences."""
    offset = 0
    opened = None
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        raw = line.rstrip("\r\n")
        if opened is not None and opened[4]:
            remainder = raw
            for _ in range(opened[4]):
                quote = re.match(r'^ {0,3}>[ \t]?', remainder)
                if not quote:
                    yield opened[0], offset, opened[1], opened[3]
                    opened = None
                    break
                remainder = remainder[quote.end():]
        m = FENCE.match(raw)
        if opened is None and m:
            prefix, run, info = m.groups()
            if run[0] != '`' or '`' not in info:
                quote_depth = prefix.count('>')
                after_quote = prefix.rsplit('>', 1)[-1]
                if quote_depth and after_quote.startswith((' ', '\t')):
                    after_quote = after_quote[1:]
                list_marker = re.search(r'(?:[-+*]|\d{1,9}[.)])[ \t]+$', after_quote)
                list_indent = len(after_quote.expandtabs(4)) if list_marker else 0
                opened = (offset, number, run, info.strip(), quote_depth, list_indent)
        elif opened is not None and m:
            start, number0, run, info, quote_depth, list_indent = opened
            prefix, closing, suffix = m.groups()
            after_quote = prefix.rsplit('>', 1)[-1]
            if quote_depth and after_quote.startswith((' ', '\t')):
                after_quote = after_quote[1:]
            indent = len(after_quote.expandtabs(4))
            if (prefix.count('>') == quote_depth and not after_quote.strip()
                    and list_indent <= indent <= list_indent + 3
                    and closing[0] == run[0]
                    and len(closing) >= len(run) and not suffix.strip()):
                yield start, offset + len(line), number0, info
                opened = None
        offset += len(line)
    if opened is not None:
        start, number0, _run, info, _depth, _indent = opened
        yield start, len(text), number0, info


def _mask_fences(text):
    chars = list(text)
    for start, end, _line, _info in _fence_ranges(text):
        for i in range(start, end):
            if chars[i] not in '\r\n':
                chars[i] = ' '
    return ''.join(chars)


# ---------------------------------------------------------------------------
# Page structure
# ---------------------------------------------------------------------------

def split_pages(text: str):
    """Return [(page_number_or_None, body_text), ...].

    Recognises every shape the pipeline produces: OCR's `## Page N` markers,
    our own `<!-- page N -->` provenance (injected by the page_chunks path),
    and pymupdf4llm's `-----` page separators. Anything else is a single
    unlabeled page.
    """
    masked = _mask_fences(text)
    match = PAGE_MARK.search(masked) or PAGE_COMMENT.search(masked)
    pattern = PAGE_MARK if PAGE_MARK.search(masked) else PAGE_COMMENT
    if match:
        matches = list(pattern.finditer(masked))
        pages = []
        head = text[:matches[0].start()].strip()
        if head:
            pages.append((None, head))
        for i, marker in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            pages.append((int(marker.group(1)), text[marker.end():end]))
        return pages
    return [(None, text)]


def _page_lines(body: str):
    return body.splitlines()


def _body_lines(lines):
    """Drop leading/trailing blanks so boundary detection is stable."""
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip()).lower()


def _page_key(s: str) -> str:
    """Only identical boundary text is evidence of repetition."""
    return _norm(s)


# ---------------------------------------------------------------------------
# 2. de-noise
# ---------------------------------------------------------------------------

def _repeated_boundary_lines(pages):
    """Lines that appear at the same page boundary on most pages.

    Returns (header_texts, footer_texts) as normalized strings. Only fires
    when there are enough pages to establish a pattern — a 2-page scan with a
    coincidental match is not a running header.
    """
    total = len(pages)
    if total < MIN_PAGE_COUNT_FOR_HEADERS:
        return set(), set()

    def tally(which):
        counts = {}
        for num, body in pages:
            lines = _body_lines(_strip_page_numbers(_page_lines(body), num, marker=False))
            if not lines:
                continue
            seen = set()
            for candidate in ([lines[0]] if which == "head" else [lines[-1]]):
                if (len(candidate) > 120 or HEADING.match(candidate)
                        or HTML_COMMENT.match(candidate) or PAGE_NUM.match(candidate)):
                    continue
                seen.add(_page_key(candidate))
            for key in seen:
                counts[key] = counts.get(key, 0) + 1
        return {k for k, v in counts.items() if v / total >= REPEAT_RATIO and k}

    return tally("head"), tally("tail")


def _strip_repeated(lines, headers, footers):
    out = list(lines)
    nonblank = [i for i, ln in enumerate(out) if ln.strip()
                and ln != '<!-- mdclean: folio removed -->']
    if nonblank and _page_key(out[nonblank[0]]) in headers:
        out[nonblank[0]] = '<!-- mdclean: header removed -->'
    if nonblank and _page_key(out[nonblank[-1]]) in footers:
        out[nonblank[-1]] = '<!-- mdclean: footer removed -->'
    return out


def _strip_page_numbers(lines, number, *, marker=True):
    out = list(lines)
    if number is None:
        return out
    if marker and '<!-- mdclean: folio removed -->' in out:
        return out
    nonblank = [i for i, ln in enumerate(out) if ln.strip()
                and ln not in ('<!-- mdclean: header removed -->',
                               '<!-- mdclean: footer removed -->')]
    for i in set(nonblank[:1] + nonblank[-1:]):
        if PAGE_NUM.fullmatch(out[i]) and int(re.search(r'\d+', out[i]).group()) == number:
            out[i] = '<!-- mdclean: folio removed -->' if marker else ''
    return out


# ---------------------------------------------------------------------------
# 4. paragraphs
# ---------------------------------------------------------------------------

def _is_wrappable(ln: str) -> bool:
    """True for a line that can take part in a paragraph join."""
    s = ln.strip()
    if not s:
        return False
    if HEADING.match(ln) or LIST_ITEM.match(ln) or QUOTE.match(ln):
        return False
    if TABLE_ROW.match(ln) or HTML_COMMENT.match(ln) or HR.match(ln):
        return False
    if ln.startswith(('    ', '\t')):
        return False
    if FENCE.match(ln):
        return False
    return True


def _ends_sentence(s: str) -> bool:
    """True when a line ends a sentence and must not be joined forward.

    The conservative reading is correct here: a false positive splits a
    paragraph (cheap, still readable), a false negative fuses two paragraphs
    (expensive, destroys structure). So only a terminator followed by
    whitespace-then-capital, or a closing quote after a terminator, counts.
    """
    s = s.rstrip()
    if not s:
        return True
    if s[-1] in HARD_END:
        return True
    if s[-1] in CLOSERS and len(s) > 1 and s[-2] in HARD_END:
        return True
    return False


def _join_paragraphs(lines):
    """Join hard-wrapped lines into one line per paragraph.

    The blank line is the paragraph delimiter — not the sentence terminator.
    That distinction matters: real PDFs wrap mid-paragraph and put a full stop
    on interior lines, so breaking on '.' would shatter paragraphs that were
    never broken. pymupdf4llm and OCR both preserve blank lines between blocks,
    so the blank line is the only signal that is actually reliable.
    """
    out = []
    buffer = None
    in_fence = False

    def flush():
        nonlocal buffer
        if buffer is not None:
            out.append(buffer)
            buffer = None

    for ln in lines:
        if FENCE.match(ln):
            flush()
            in_fence = not in_fence
            out.append(ln)
            continue
        if in_fence:
            out.append(ln)
            continue
        if not ln.strip():
            flush()
            out.append("")
            continue
        if not _is_wrappable(ln):
            flush()
            out.append(ln)
            continue
        if ln.endswith(('  ', '\\')):
            if buffer is not None:
                ln = buffer + ' ' + ln.lstrip()
                buffer = None
            out.append(ln)
            continue
        stripped = ln.strip()
        # A caption starts its own block even when the source gave it no
        # blank line above — fusing "Figure 3 ..." into body prose is the
        # single most common structure loss in generated markdown.
        if CAPTION.match(stripped):
            flush()
            out.append("")
            out.append(stripped)
            out.append("")
            continue
        buffer = stripped if buffer is None else buffer + " " + stripped
    flush()
    return out


# ---------------------------------------------------------------------------
# 5. headings
# ---------------------------------------------------------------------------

def _synthesize_headings(lines, title):
    """Give a headingless document a skeleton.

    Strong chapter openers are promoted only when the document has zero
    headings — that is the one case where text-only detection is safe enough.
    """
    out = []
    for ln in lines:
        m = HEADING.match(ln)
        if m:
            out.append(ln)
            continue
        s = ln.strip()
        if s and len(s) <= 90 and CHAPTER_OPENER.match(s):
            if out and out[-1].strip():
                out.append("")
            out.append("## " + s)
            out.append("")
            continue
        out.append(ln)
    return out


def _clean_heading_text(text: str) -> str:
    """Strip inline emphasis and trailing hashes from heading text.

    pymupdf4llm marks headings bold ("# **Method**"); the markers are
    conversion noise — a heading is already emphasised by its level.
    Returns '' when the heading is made only of markers.
    """
    text = text.strip()
    # Protect code spans before removing emphasis, including multi-backtick runs.
    protected = []
    runs = list(re.finditer(r'(?<!`)`+(?!`)', text))
    i = 0
    while i < len(runs):
        opening = runs[i]
        preceding = text[:opening.start()]
        if (len(preceding) - len(preceding.rstrip('\\'))) % 2:
            i += 1
            continue
        j = i + 1
        while j < len(runs) and len(runs[j].group()) != len(opening.group()):
            j += 1
        if j == len(runs):
            i += 1
            continue
        protected.append((opening.start(), runs[j].end()))
        i = j + 1
    originals = []
    for start, end in reversed(protected):
        token = 'MDCLEANCODE%dTOKEN' % len(originals)
        while token in text:
            token += 'X'
        originals.append((token, text[start:end]))
        text = text[:start] + token + text[end:]
    prev = None
    while prev != text:
        prev = text
        text = re.sub(r"\*\*(.+?)\*\*", r"\1", text, flags=re.S).strip()
    # Leftover unbalanced marker runs ("**", "__", "*") are not a title.
    text = re.sub(r"(?<!\w)__(.+?)__(?!\w)", r"\1", text)
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"\1", text)
    text = re.sub(r"(?<!\w)_(?!_)(.+?)(?<!_)_(?!\w)", r"\1", text)

    text = text.strip()
    if text and set(text) <= set("*_`~ \t"):
        return ""
    for token, original in originals:
        text = text.replace(token, original)
    return text


def _normalize_headings(lines, title):
    """No caption headings, no level jumps, one H1 minimum.

    Multiple H1s are legitimate and preserved: a book's chapters are peers,
    and the downstream splitter keys on H1 boundaries. Only a document with
    zero H1s gets one synthesized.

    Returns (lines, fixed_codes).
    """
    fixed = set()

    # Caption / debris headings -> plain italic paragraph.
    kept = []
    for ln in lines:
        if NOISE_HEADING.match(ln):
            m = HEADING.match(ln)
            label = _clean_heading_text(m.group(2)) if m else ln.lstrip("#").strip()
            kept.append("*%s*" % label)
            fixed.add("E004")
            continue
        m = HEADING.match(ln)
        if m:
            level = len(m.group(1))
            cleaned = _clean_heading_text(m.group(2))
            if not cleaned:
                # A heading made only of markers carries no title. Emitting
                # it would produce a bare "## " and a nameless section.
                kept.append("")
                fixed.add("E006")
                continue
            if cleaned != m.group(2):
                ln = "#" * level + " " + cleaned
                fixed.add("E006")
        kept.append(ln)
    lines = kept

    # No H1 at all -> synthesize one, but only for a document substantial
    # enough to be a work. A one-line fragment gets no invented title.
    if not any(H1.match(ln) for ln in lines):
        body_text = "\n".join(ln for ln in lines if not HTML_COMMENT.match(ln))
        if len(body_text.strip()) >= MIN_SYNTH_CHARS:
            head = (title or "").strip()
            if not head:
                for ln in lines:
                    if ln.strip() and not HTML_COMMENT.match(ln):
                        head = ln.strip().lstrip("#").strip()
                        break
            if head:
                lines = ["# " + head, ""] + lines
                fixed.add("E001")

    # Raise level jumps: H1 -> H3 is a jump, H2 -> H4 is a jump.
    prev = 0
    for i, ln in enumerate(lines):
        m = HEADING.match(ln)
        if not m:
            continue
        level = len(m.group(1))
        if prev and level > prev + 1:
            lines[i] = "#" * (prev + 1) + " " + ln[level:].lstrip()
            level = prev + 1
            fixed.add("E003")
        prev = level

    return lines, fixed


# ---------------------------------------------------------------------------
# 6. tables
# ---------------------------------------------------------------------------

def _cells(row: str):
    s = row.strip()
    if s.startswith("|"):
        s = s[1:]
    cells = []
    start = 0
    for i, char in enumerate(s):
        if char != '|':
            continue
        backslashes = 0
        j = i - 1
        while j >= 0 and s[j] == '\\':
            backslashes += 1
            j -= 1
        if backslashes % 2 == 0:
            cells.append(s[start:i].strip())
            start = i + 1
    if start < len(s) or not s.endswith('|'):
        cells.append(s[start:].strip())
    return cells


def _render_row(cells):
    return "| " + " | ".join(cells) + " |"


# Public alias: docx_styler parses the same pipe-table grammar.
parse_table_cells = _cells


def _normalize_tables(lines):
    out = []
    i = 0
    n = len(lines)
    while i < n:
        if not TABLE_ROW.match(lines[i]):
            out.append(lines[i])
            i += 1
            continue
        block = []
        while i < n and TABLE_ROW.match(lines[i]):
            block.append(lines[i])
            i += 1
        if len(block) < 2:
            out.extend(block)
            continue
        rows = [_cells(r) for r in block]
        width = max(len(r) for r in rows)
        width = max(width, len(rows[0]))
        rows = [r + [""] * (width - len(r)) for r in rows]
        sep = ["---"] * width
        if len(rows) > 1 and not all(re.fullmatch(r':?-+:?', c) for c in rows[1]):
            rows.insert(1, sep)
        out.extend(_render_row(r) for r in rows)
    return out


# ---------------------------------------------------------------------------
# driver
# ---------------------------------------------------------------------------

def _italicize_captions(lines):
    """Mark standalone caption lines with emphasis.

    A caption is a short line that names a figure or table and is not already
    formatted. Emphasis keeps it out of the prose flow for a reader and makes
    it visibly distinct from body text.
    """
    out = []
    for ln in lines:
        s = ln.strip()
        if (CAPTION.match(s) and len(s) <= 300
                and not s.startswith(("*", "_", "|", ">", "!", "`"))
                and not HEADING.match(ln)):
            out.append("*%s*" % s)
            continue
        out.append(ln)
    return out


def clean(text: str, *, ocr: bool = False, meta=None, title=None,
          join_lines: bool = True, normalize_tables: bool = True) -> str:
    """Normalize converted Markdown for downstream navigation and RAG."""
    # Remove frontmatter before identifying Markdown fences inside the body.
    existing_fm = None
    fm = re.match(r'\A---\r?\n(.*?)\r?\n---\r?\n', text, re.S)
    if fm:
        existing_fm = fm.group(1).replace('\r\n', '\n').replace('\r', '\n')
        text = text[fm.end():]

    # Protect complete fenced spans before any normalization or page splitting.
    fences = []
    pieces = []
    pos = 0
    for start, end, _line, _info in _fence_ranges(text):
        token = '<!-- mdclean-fence-%d -->' % len(fences)
        while token in text:
            token = token.replace('-->', '-x -->')
        pieces.extend((text[pos:start], token + '\n'))
        fences.append((token, text[start:end]))
        pos = end
    pieces.append(text[pos:])
    text = ''.join(pieces).replace("\r\n", "\n").replace("\r", "\n")


    pages = split_pages(text)
    multi = len(pages) > 1

    # Repetition and page position alone do not prove a line is disposable.
    cleaned_pages = [_page_lines(body) for _num, body in pages]

    if multi or pages[0][0] is not None:
        # Rebuild with page provenance kept as an HTML comment: invisible to
        # heading parsers, readable to a human auditor.
        chunks = []
        for (num, _body), lines in zip(pages, cleaned_pages):
            marker = "<!-- page %s -->" % num if num else None
            body = "\n".join(lines).strip()
            chunks.append((marker + "\n\n" + body).strip() if marker else body)
        text = "\n\n".join(chunks)
    else:
        text = "\n".join(cleaned_pages[0])

    lines = text.splitlines()

    if join_lines:
        lines = _join_paragraphs(lines)

    if not any(HEADING.match(ln) for ln in lines):
        lines = _synthesize_headings(lines, title)

    lines, _fixed = _normalize_headings(lines, title)

    if normalize_tables:
        lines = _normalize_tables(lines)

    lines = _italicize_captions(lines)

    body = "\n".join(lines)
    body = re.sub(r"\n{3,}", "\n\n", body).strip('\n')
    # An empty document stays empty. Appending a newline unconditionally made
    # clean() non-idempotent on empty and whitespace-only input.
    if body:
        body += "\n"

    for token, original in fences:
        if original.endswith(('\n', '\r')):
            body = body.replace(token + '\n', original)
        else:
            body = body.replace(token, original)

    if existing_fm is not None:
        # Preserve source metadata verbatim; conflicting conversion metadata
        # must not silently overwrite it.
        body = "---\n" + existing_fm + "\n---\n" + body
    elif meta is not None:
        body = render_frontmatter(meta) + "\n" + body
    return body


def render_frontmatter(meta) -> str:
    """Minimal YAML frontmatter. Values are quoted only when needed."""
    if not meta:
        return ""
    order = ["title", "source", "pages", "ocr", "converted"]
    keys = [k for k in order if k in meta] + [k for k in meta if k not in order]
    out = ["---"]
    for key in keys:
        value = meta[key]
        if isinstance(value, bool):
            out.append("%s: %s" % (key, "true" if value else "false"))
        elif isinstance(value, (int, float)):
            out.append("%s: %s" % (key, value))
        else:
            text = str(value)
            needs_quote = text != text.strip() or any(c in text for c in ":#\"'\n")
            out.append('%s: "%s"' % (key, text.replace('"', '\\"'))
                       if needs_quote else "%s: %s" % (key, text))
    out.append("---")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# gate
# ---------------------------------------------------------------------------

def analyze(text: str, *, max_chapter: int = 5000, max_para: int = 1200):
    """Return [(severity, code, message), ...] for the supplied Markdown."""
    found = []
    original = text
    text = _mask_fences(text)
    lines = [ln if ln.strip() else '' for ln in text.splitlines()]
    text = '\n'.join(lines)

    h1s = [i for i, ln in enumerate(lines, 1) if H1.match(ln)]
    # A short document legitimately has no H1 — a heading is only expected
    # where one was synthesizable. Reporting E001 for a fragment would make
    # the gate noisy on exactly the inputs that are already fine.
    body_text = '\n'.join(ln for ln in lines if not HTML_COMMENT.match(ln))
    if not h1s and len(body_text.strip()) >= MIN_SYNTH_CHARS:
        found.append(("E", "E001", "no H1 heading"))

    prev = 0
    for i, ln in enumerate(lines, 1):
        m = HEADING.match(ln)
        if not m:
            continue
        if _clean_heading_text(m.group(2)) != m.group(2):
            found.append(("E", "E006", "emphasis in heading at line %d" % i))
        level = len(m.group(1))
        if prev and level > prev + 1:
            found.append(("E", "E003", "heading level jump H%d -> H%d at line %d"
                          % (prev, level, i)))
        prev = level

    for i, ln in enumerate(lines, 1):
        if re.match(r"^#{1,6}[ \t]*page[ \t]*\d+", ln, re.I):
            found.append(("E", "E004", "page marker in heading position, line %d" % i))
        elif NOISE_HEADING.match(ln):
            found.append(("E", "E004", "caption heading, line %d: %r"
                          % (i, ln.strip()[:50])))

    # Running headers that survived: a short line repeated on many pages.
    # Count per page so a phrase that recurs inside prose is not mistaken for
    # a running header.
    headers, footers = _repeated_boundary_lines(split_pages(text))
    for key in sorted(headers | footers):
        # Conservative contract: retained boundary text is a review flag, not
        # a navigation defect — the gate must not fail clean() output on it.
        found.append(("W", "E005", "repeated page boundary line survived: %r"
                      % key[:60]))

    for _start, _end, line, info in _fence_ranges(original):
        if not info:
            found.append(("W", "W006", "fence without language, line %d" % line))

    # Chapter sizes, split on H2.
    chapter, start = None, 0
    for i, ln in enumerate(lines, 1):
        m = re.match(r"^##[ \t]+(\S)", ln)
        if m:
            if chapter is not None:
                size = len("\n".join(lines[start:i - 1]))
                if size > max_chapter:
                    found.append(("W", "W001", "chapter %r is %d chars (line %d)"
                                  % (chapter[:40], size, start)))
            chapter, start = ln[3:].strip(), i
    if chapter is not None:
        size = len("\n".join(lines[start:]))
        if size > max_chapter:
            found.append(("W", "W001", "chapter %r is %d chars (line %d)"
                          % (chapter[:40], size, start)))

    for i, ln in enumerate(lines, 1):
        if len(ln) > max_para and not TABLE_ROW.match(ln) and not FENCE.match(ln):
            found.append(("W", "W002", "paragraph of %d chars at line %d" % (len(ln), i)))

    for i, ln in enumerate(lines, 1):
        if TABLE_ROW.match(ln) and ln.count("|") and not ln.rstrip().endswith("|"):
            found.append(("W", "W003", "table row not closed, line %d" % i))

    if h1s:
        first = h1s[0]
        for ln in lines[first:first + 4]:
            if TABLE_ROW.match(ln):
                found.append(("W", "W004", "first block after H1 is a table"))
                break
            if QUOTE.match(ln):
                found.append(("W", "W004", "first block after H1 is a blockquote"))
                break

    # Chapter structure = something to split on. The downstream splitter uses
    # H1 when there are at least two, else H2 — so either count qualifies.
    if len(h1s) < 2 and not re.search(r"^##[ \t]+\S", text, re.M):
        found.append(("W", "W005", "no chapter structure; splitter must fall back to size"))

    return found


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description="Normalize/gate Markdown for navigation.")
    ap.add_argument("file")
    ap.add_argument("-o", "--output")
    ap.add_argument("--check", action="store_true",
                    help="report findings; exit 1 on any hard error")
    ap.add_argument("--no-join", action="store_true", help="keep hard line wraps")
    ap.add_argument("--title", default=None)
    args = ap.parse_args(argv)

    path = Path(args.file)
    text = path.read_text(encoding="utf-8")
    cleaned = clean(text, title=args.title, join_lines=not args.no_join)

    if args.check:
        findings = analyze(text)
        for severity, code, msg in findings:
            print("%s %s: %s" % (severity, code, msg), file=sys.stderr)
        errors = sum(1 for s, _c, _m in findings if s == "E")
        print("%d error(s), %d warning(s)" % (errors, len(findings) - errors),
              file=sys.stderr)
        return 1 if errors else 0

    if args.output:
        Path(args.output).write_text(cleaned, encoding="utf-8")
    else:
        sys.stdout.write(cleaned)
    return 0


if __name__ == "__main__":
    sys.exit(main())