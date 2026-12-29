<!-- SPDX-FileCopyrightText: 2026 kirijin <avel.ronin@gmail.com> -->
<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->

<p align="center">
  <img src="https://raw.githubusercontent.com/kirijin/mark-dawn/main/logo.png" width="200">
</p>

<p align="center">
  <b>mark-dawn</b> — drop a document, get clean Markdown.
</p>

mark-dawn watches a folder and converts every document you drop in: scanned PDFs (OCR), digital PDFs, DjVu, photos of documents, and Office files. Every conversion passes a structure gate and writes a QC report. Optional styled DOCX output.

> [!NOTE]
> **Maintainers:** upload `assets/markdawn-social-preview.png` under repo Settings → Social preview. GitHub shows that image as the share card.

## Install

All installers run without root/sudo and place `mark-dawn` in `~/.local/bin/`.

Installs pin to the v2.3.3 release. The installer scripts download every component from that tag. Set `MARK_DAWN_REF=main` to track the development branch.

**Linux** (any distro with podman or docker) — Podman/Docker container:
```bash
curl -fsSL https://raw.githubusercontent.com/kirijin/mark-dawn/refs/tags/v2.3.3/install.sh | MARK_DAWN_REF=v2.3.3 bash
```

**macOS 26+ (Tahoe)** — Apple Container:
```bash
curl -fsSL https://raw.githubusercontent.com/kirijin/mark-dawn/refs/tags/v2.3.3/install-macos-container.sh | MARK_DAWN_REF=v2.3.3 bash
```

**macOS pre-26** — Homebrew + Python venv: `install-macos.sh` detects the macOS version and runs the Homebrew path `install-macos-brew.sh`. Homebrew installs pandoc and djvulibre. The Python venv holds the remaining dependencies.

**Windows** (PowerShell 3+) — MSYS2 portable, no admin:
```powershell
powershell -c "$env:MARK_DAWN_REF = 'v2.3.3'; iwr -Uri 'https://raw.githubusercontent.com/kirijin/mark-dawn/refs/tags/v2.3.3/install.ps1' -UseBasicParsing | iex"
```

> [!IMPORTANT]
> **Windows:** the installer adds a Windows Defender exclusion for the install directory and removes it on uninstall. The exclusion stops on-access scanning from throttling conversions. Remove the exclusion if you prefer full scanning.

Self-contained in `%USERPROFILE%\mark-dawn\`. No admin, no package manager.

## Use

```bash
mark-dawn start                 # watcher on ~/Documents/Inbox
mark-dawn stop
mark-dawn convert file.pdf      # → ~/Documents/Research/file.md
mark-dawn convert scan.djvu --docx
mark-dawn convert scan.pdf --langs eng+rus
mark-dawn logs                  # follow watcher logs
mark-dawn status
mark-dawn update
mark-dawn install-systemd       # Linux: start on boot as a user service
```

`install-service` is the macOS equivalent. It registers a `launchd` service. Remove either service with `mark-dawn uninstall`.

Windows:
```powershell
& "$env:USERPROFILE\mark-dawn\mark-dawn.bat" start
& "$env:USERPROFILE\mark-dawn\mark-dawn.bat" convert "C:\doc.pdf"
```

## How it works

Drop a file into `Inbox/`. For DOCX output, drop it into `Inbox/2docx/`. To force Markdown routing, use `Inbox/2md/`. The watcher starts the conversion after a 3-second debounce.

| Extension | Handler |
|-----------|---------|
| `.pdf` | digital (pymupdf4llm) or scanned (fitz render → RapidOCR) |
| `.djvu` | djvutxt, fallback to render → OCR |
| images | RapidOCR directly |
| Office / html / csv / rtf | markitdown |
| plugins | `HANDLERS` registry (see below) |

Output lands in `Research/`. Originals stay in `Inbox/` on success and on failure.

The watcher records each successful source path and content hash in `Research/.mark-dawn-processed/`. This state directory sits outside the inbox.

- The watcher skips unchanged successful inputs on later events and restarts.
- The watcher converts changed inputs again. It also converts inputs whose output is missing.
- Keep this directory to retain the conversion history.
- If the history cannot be written, the conversion is not recorded as successful and may run again, producing another output.
- After three failed attempts, the watcher logs the failure and leaves the original in place. Edit the file or restart the watcher to retry.
- The output directory must sit outside the inbox.
- Watcher conversions run serially to prevent output-name collisions.

**Security model.** The converter refuses symlinked inputs (`O_NOFOLLOW` where the platform provides it). It snapshots the file from one open descriptor and applies a size cap. A path swapped for a symlink between the check and the open fails the conversion. The converter does not follow the swap to the target. Descriptor-identity checks detect mutation during the read and replacement after the snapshot, before publication.

> [!IMPORTANT]
> Keep the inbox writable only by trusted users. A different regular file swapped in before the open converts as itself, faithful to the bytes at the path.

On Windows, the watcher treats an existing converter lock with a PID as live, because process liveness cannot be checked safely via `os.kill`. Stale lock files may need manual removal after you check that the owner is no longer running.

### Pipeline

The diagram shows every route from input to output:

```mermaid
graph LR
    A[Input file] --> B{Type?}
    B -->|Digital PDF| C[pymupdf4llm]
    B -->|Scanned PDF| D[fitz raster]
    B -->|Image| D
    B -->|Office doc| E[markitdown]
    B -->|DjVu| F{djvutxt works?}
    F -->|yes| G[native text]
    F -->|no| D
    D --> H["RapidOCR (ONNX)"]
    H --> C
    C --> M[mdclean]
    G --> M
    E --> M
    M --> I[.md file]
    I --> J{--docx?}
    J -->|yes| K[python-docx / pandoc]
    K --> L[.docx file]
```

### Structure cleanup (mdclean)

The converter sends every producer's output through `mdclean.py` before writing the file. The converters extract text. `mdclean` makes that text **navigable**: readable as a document, and usable by a retrieval layer.

Stages, in order:

- **Page de-noise** — running headers, footers, and folios repeat across pages. mdclean detects them by repetition and removes them. Digital PDFs carry `<!-- page N -->` provenance, so de-noise has page boundaries to key on. pymupdf4llm emits no page markers by default.
- **Paragraph repair** — mdclean joins hard-wrapped lines into one line per paragraph. The blank line is the delimiter. Fenced code and lists are never joined.
- **Heading normalization** — mdclean strips inline emphasis (`# **Method**` → `# Method`), demotes caption headings (`### Figure 3`) to italics, and raises level jumps. mdclean synthesizes a title for substantial documents that lack one.
- **Table repair** — mdclean pads GFM rows to a consistent width and inserts the separator row.
- **Frontmatter** — mdclean writes `source`, `pages`, `ocr`, and `converted` as YAML.
- **Quality gate** — each conversion writes `<name>.md.qc.json` with error and warning counts. The watcher logs a `WARN:` line when structure errors remain.

Standalone, on any Markdown file:

```bash
python3 mdclean.py FILE.md --check     # gate; exit 1 on structure errors
python3 mdclean.py FILE.md -o OUT.md   # write a cleaned copy
```

Findings are codes, not prose. CI can fail on structure without failing on style. The error codes: `E001` no H1 · `E003` level jump · `E004` page marker or caption in heading position · `E006` emphasis in heading · `W001` oversized chapter. The warning codes: `E005` running header or folio survived — a review flag, because de-noising is opt-in · `W005` no chapter structure.

### Plugins

Add a handler without touching core. Drop a module into `~/.config/mark-dawn/plugins/`, set `MARK_DAWN_PLUGINS=module.name`, or ship a pip package with a `mark_dawn.handlers` entry point. A handler needs `.extensions` (a set of suffixes) and `.convert(file_path, out_md)`. See `examples/plugin_txt.py`.

### OCR

Six languages ship by default: `eng+rus+fra+deu+chi_sim+jpn`. Set other languages with `MARK_DAWN_LANGS=eng+spa+ara+por`. Codes are Tesseract-style and map to RapidOCR types internally. This mapping needs no separate language pack install. RapidOCR loads one recognition model per run: the first non-English configured language wins. Mixed-script pages are therefore best-effort, not simultaneously multilingual.

MuPDF measures the average text chars/page to tell digital from scanned PDFs. Above 100 → digital (fast path). At or below → render at 200 DPI and OCR. The converter rejects PDFs and DjVu files exceeding 50 pages (`MARK_DAWN_MAX_PAGES`) instead of truncating them. DjVu conversion requires a readable page count. Rendered images have a max dimension of 2400 px (`MARK_DAWN_MAX_DIM`). OCR page errors and empty aggregate text fail the conversion. The converter allows individual blank pages.

## Configuration

Environment variables configure the pipeline. The launcher also offers `mark-dawn config set --data-dir ~/Docs --langs eng+spa`:

| Variable | Default | Purpose |
|----------|---------|---------|
| `MARK_DAWN_DATA_DIR` | `~/Documents` | base data directory |
| `MARK_DAWN_LANGS` | `eng+rus+fra+deu+chi_sim+jpn` | OCR languages |
| `MARK_DAWN_INBOX_DIR` | `$DATA_DIR/Inbox` | input watch folder |
| `MARK_DAWN_OUT_DIR` | `$DATA_DIR/Research` | output destination |
| `MARK_DAWN_FAILED_DIR` | `$DATA_DIR/Inbox_Failed` | legacy failed-input directory (watcher retains originals) |
| `MARK_DAWN_MAX_PAGES` | `50` | maximum PDF or DjVu pages. The converter rejects larger files |
| `MARK_DAWN_MAX_DIM` | `2400` | max image dimension (px) |
| `MARK_DAWN_DESKEW` | `1` | deskew tilted pages before OCR (0 = off) |
| `MARK_DAWN_RTL` | `1` | flip RTL text to logical order (0 = off) |
| `MARK_DAWN_XY_CUT` | `1` | reorder OCR lines for multi-column (0 = off) |
| `MARK_DAWN_SCRIPT_FIX` | `1` | auto-detect script per line (0 = off) |
| `MARK_DAWN_MAX_INPUT_MB` | `200` | input size cap |
| `MARK_DAWN_WORKERS` | `1` | watcher threads |
| `MARK_DAWN_STATUS_PORT` | `0` | HTTP status endpoint (0 = off) |
| `MARK_DAWN_CONVERT_TIMEOUT` | `max(900, MAX_PAGES × 12s)` | per-conversion timeout in seconds |
| `MARK_DAWN_KEEP_RAW` | unset | write `.raw` sidecar |
| `MARK_DAWN_LLM_URL` | unset | optional LLM cleanup endpoint |
| `MARK_DAWN_LLM_CLEANUP` | unset | enable LLM cleanup (`1`) |
| `MARK_DAWN_PLUGIN_DIR` | `~/.config/mark-dawn/plugins` | plugin discovery |
| `MARK_DAWN_PLUGINS` | unset | comma-separated plugin modules |
| `MARK_DAWN_IMAGE` | `docker.io/kirijin/mark-dawn:latest` | container image |

Linux and macOS-container launchers forward these toggles into the container when you set them on the host. Plugin directories need a volume mount and are not forwarded.

## Build locally

```bash
git clone https://github.com/kirijin/mark-dawn.git
cd mark-dawn
podman build -t mark-dawn:latest .
pip install pymupdf4llm markitdown[all] watchdog python-docx
python3 convert_pdf.py ~/doc.pdf
```

## Troubleshooting

- **Container won't start (Linux)**: check that podman/docker runs (`podman info`). The launcher runs containers with `--security-opt label=disable` and `--userns=keep-id`. Files dropped into the inbox **after** container start otherwise carry a host SELinux label that the confined container cannot read. The old `:Z` relabel covered only content present at start. The image's non-root user also could not write the mounts.
- **OCR inaccurate / missing languages**: `mark-dawn config set --langs eng+spa+ara+por && mark-dawn restart`.
- **`--docx` ignored**: old `entrypoint.sh` dropped args. Newer releases pass the flag through. Run `mark-dawn update`.
- **macOS Apple Container won't start**: check the architecture — `container run --rm --arch linux/arm64 docker.io/kirijin/mark-dawn:latest uname -m`.
- **Windows DLL errors**: `.\\mark-dawn.ps1 -ForceRedownload`.

## Credits

- [pymupdf4llm](https://pypi.org/project/pymupdf4llm/) — PDF→Markdown (AGPL-3.0)
- [markitdown](https://pypi.org/project/markitdown/) — Office docs→Markdown (MIT)
- [RapidOCR](https://github.com/RapidAI/RapidOCR) — ONNX OCR, replaces Tesseract (Apache-2.0)
- [onnxruntime](https://onnxruntime.ai/) — inference engine (MIT)
- [djvulibre](https://djvu.sourceforge.net/) — DjVu processing (GPL-2.0-or-later)
- [watchdog](https://pypi.org/project/watchdog/) — filesystem watcher (MIT)
- [pandoc](https://pandoc.org/) — Markdown→DOCX styling (GPL-2.0-or-later)
- [python-docx](https://github.com/python-openxml/python-docx) — DOCX manipulation (MIT)
- [Pillow](https://python-pillow.org/) — image handling (MIT-CMU)

## License

mark-dawn is licensed under the GNU Affero General Public License, either
version 3 or (at your option) any later version (SPDX: `AGPL-3.0-or-later`).
This program is free software: you can redistribute it and/or modify it under
the terms of the GNU Affero General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option) any
later version.

Notes on the dependency licences: the PDF conversion path imports
PyMuPDF/pymupdf4llm, which is AGPL-3.0 (or a commercial Artifex licence).
The distributed pipeline is therefore AGPL-3.0 as a combined work. pandoc and djvulibre
The pipeline invokes them as separate programs. They remain under their own
licences (GPL-2.0-or-later). Releases up to and including f38114e were distributed
under the MIT licence. Those versions remain MIT.
