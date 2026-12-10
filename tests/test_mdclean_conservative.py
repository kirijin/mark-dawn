"""Regressions for lossless handling of ambiguous Markdown constructs."""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mdclean


def test_fence_is_opaque_to_all_cleaning_and_analysis():
    block = ('````python\n## Page 8\n42\n-----\n### Figure 3\n'
             '| a\\|b | c |\n| :--- | ---: |\n'
             'real-\nhyphen\n```\n\n\nＡ  \n````')
    src = '# Title\n\n' + block + '\n\n## Section\n\nText.\n'
    out = mdclean.clean(src)
    assert block in out
    assert mdclean.clean(out) == out
    findings = mdclean.analyze(src, max_para=30)
    assert not any(c in {'E003', 'E004', 'E005', 'E006', 'W002', 'W003'}
                   for _, c, _ in findings)
    assert len(mdclean.split_pages(src)) == 1


def test_mismatched_fence_does_not_close_block():
    src = '# T\n\n~~~text\n```\n## Page 99\n### **inside**\n~~~\n'
    assert src == mdclean.clean(src)
    assert not any(c in {'E004', 'E006'} for _, c, _ in mdclean.analyze(src))


def test_fence_only_content_does_not_create_findings():
    src = '```text\n' + ('x' * 2000) + '\n```\n'
    findings = mdclean.analyze(src)
    assert not any(c in {'E001', 'W001', 'W002'} for _, c, _ in findings)
    assert mdclean.clean(src) == src


def test_nested_fences_and_markdown_breaks_are_preserved():
    src = '# T\n\n> ```sh\n> ### **no**\n> ```\n\nFirst  \nSecond\n\n    code  \n'
    assert mdclean.clean(src) == src
    assert not any(c == 'E006' for _, c, _ in mdclean.analyze(src))


def test_heading_inline_code_remains_code():
    src = '# `code`\n'
    assert mdclean.clean(src) == src
    assert not any(c == 'E006' for _, c, _ in mdclean.analyze(src))


def test_unclosed_fence_retains_trailing_blank_lines():
    src = '# T\n\n```text\ninside\n\n\n'
    assert mdclean.clean(src) == src
    assert mdclean.clean(mdclean.clean(src)) == src


def test_numeric_content_and_only_matching_boundary_folios():
    src = ('<!-- page 1 -->\n\n2024\n\n42\n\nbody 1\n\n1\n\n'
           '<!-- page 2 -->\n\n100\n\nbody 2\n\n2\n')
    out = mdclean.clean(src)
    assert '\n2024\n' in out and '\n42\n' in out and '\n100\n' in out
    assert '\n1\n' in out and '\n2\n' in out
    assert mdclean.clean(out) == out


def test_repeated_numeric_content_is_never_a_header():
    src = '\n\n'.join(f'<!-- page {i} -->\n\n42\n\nunique {i}' for i in range(1, 5))
    out = mdclean.clean(src)
    assert out.count('\n42\n') == 4
    assert mdclean.clean(out) == out


def test_distinct_numbered_boundary_lines_are_not_repeated():
    src = '\n\n'.join(f'<!-- page {i} -->\n\nResult {i}\n\nunique {i}' for i in range(1, 5))
    out = mdclean.clean(src)
    assert all(f'Result {i}' in out for i in range(1, 5))
    assert not any(c == 'E005' for _, c, _ in mdclean.analyze(src))


def test_folio_followed_by_repeated_footer():
    src = '\n\n'.join(f'<!-- page {i} -->\n\nunique {i}\n\n{i}\n\nFooter' for i in range(1, 5))
    out = mdclean.clean(src)
    assert out.count('Footer') == 4
    assert all(f'\n{i}\n' in out for i in range(1, 5))
    assert mdclean.clean(out) == out


def test_repeated_lines_preserved_at_all_positions():
    pages = []
    for i in range(1, 5):
        pages.append(f'<!-- page {i} -->\n\nHeader\n\nunique {i}\n\nHeader\n\nFooter\n\nFooter')
    out = mdclean.clean('\n\n'.join(pages))
    assert out.count('Header') == 8
    assert out.count('Footer') == 8
    assert mdclean.clean(out) == out


def test_horizontal_rules_are_not_page_breaks():
    src = '# T\n\nBefore.\n\n---\n\nAfter.\n\n-----\n\nEnd.\n'
    out = mdclean.clean(src)
    assert '\n---\n' in out and '\n-----\n' in out
    assert len(mdclean.split_pages(src)) == 1
    assert mdclean.clean(out) == out


def test_table_escaped_pipes_and_alignment_preserved():
    src = '| A\\|B | C |\n| :--- | ---: |\n| x\\|y | z |\n'
    out = mdclean.clean(src)
    assert out == src
    assert mdclean.clean(out) == out
    assert not any(c == 'W003' for _, c, _ in mdclean.analyze(out))


def test_non_delimiter_table_row_is_preserved():
    out = mdclean.clean('| Name | Qty |\n| : | - |\n| apples | 2 |\n')
    assert '| : | - |' in out


def test_real_hyphens_and_unicode_not_erased():
    out = mdclean.clean('# T\n\nwell-\nknown and Ａ.\n')
    assert 'well-known' in out or 'well- known' in out or 'well-\nknown' in out
    assert 'Ａ' in out
    assert mdclean.clean(out) == out


def test_existing_frontmatter_survives_conversion_metadata():
    src = '---\ntitle: Source title\nauthor: Author\n---\n# Text\n'
    result = mdclean.clean(src, meta={'source': 'document.pdf'})
    assert result.startswith('---\ntitle: Source title\nauthor: Author\n---\n')


def test_frontmatter_fence_content_is_preserved():
    src = '---\ntemplate: |\n  ```\n  example\n  ```\n---\n# Title\n'
    assert mdclean.clean(src) == src
    assert mdclean.clean(mdclean.clean(src)) == src


def test_invalid_fence_closers_are_content():
    for closer in ('    ```', '- ```', '1. ```', '\t```', '``` suffix', '~~ ~'):
        src = '# T\n\n```text\n' + closer + '\n### **inside**\n```\n'
        assert mdclean.clean(src) == src
        assert not any(c == 'E006' for _, c, _ in mdclean.analyze(src))


def test_list_and_quote_fences_accept_valid_indented_closers():
    for block in ('- ```text\n  ### **inside**\n  ```\n',
                  '> ```text\n> ### **inside**\n>    ```\n'):
        src = '# T\n\n' + block + '\n## **Outside**\n'
        out = mdclean.clean(src)
        assert block in out
        assert '## Outside\n' in out
        assert mdclean.clean(out) == out


def test_unclosed_blockquote_fence_ends_at_container_boundary():
    src = '# T\n\n> ```text\n> content\n## **Outside**\n'
    out = mdclean.clean(src)
    assert '> ```text\n> content\n' in out
    assert '## Outside\n' in out
    assert mdclean.clean(out) == out
    assert any(c == 'E006' for _, c, _ in mdclean.analyze(src))


def test_heading_code_span_preserves_asterisks():
    for heading in ('# `*x*`\n', '# `` **x** ` y ``\n', '# `**`\n'):
        assert mdclean.clean(heading) == heading
        assert not any(c == 'E006' for _, c, _ in mdclean.analyze(heading))
    assert mdclean.clean('# **Title** `*code*`\n') == '# Title `*code*`\n'


def test_short_gfm_table_alignment_is_preserved():
    src = '| Left | Right | Center |\n| :- | -: | :-: |\n| a | b | c |\n'
    assert mdclean.clean(src) == src
    assert mdclean.clean(mdclean.clean(src)) == src


def test_check_reports_input_errors_and_e006(tmp_path):
    path = tmp_path / 'input.md'
    path.write_text('# **Title**\n\n#### Jump\n', encoding='utf-8')
    result = subprocess.run([sys.executable, str(Path(mdclean.__file__)), str(path), '--check'],
                            text=True, capture_output=True)
    assert result.returncode == 1
    assert 'E006' in result.stderr and 'E003' in result.stderr
    assert path.read_text(encoding='utf-8') == '# **Title**\n\n#### Jump\n'
    assert not any(c == 'E006' for _, c, _ in mdclean.analyze('# Plain\n'))
