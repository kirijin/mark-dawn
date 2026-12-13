# SPDX-FileCopyrightText: 2026 kirijin <avel.ronin@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    pandoc \
    djvulibre-bin \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r /tmp/requirements.txt

# Pre-seed the PP-OCRv5 cyrillic rec model (mobile tier): the bundled V6
# small rec model cannot serve cyrillic, and downloading at first use would
# make OCR depend on runtime network (and fail: the runtime user cannot
# write into root-owned site-packages). The rec model loads lazily on the
# first inference that actually has detections, so the seed must RUN the
# engine on an image with text — bare construction downloads nothing.
RUN python -c "from PIL import Image, ImageDraw; \
    from rapidocr import RapidOCR; \
    from rapidocr.utils.typings import ModelType, OCRVersion; \
    img = Image.new('RGB', (400, 80), 'white'); \
    ImageDraw.Draw(img).text((10, 20), 'seed', fill='black'); \
    eng = RapidOCR(params={'Rec.lang_type': 'cyrillic', 'Rec.ocr_version': OCRVersion.PPOCRV5, 'Rec.model_type': ModelType.MOBILE}); \
    eng(img)" \
    && chmod -R a+rX /usr/local/lib/python3.12/site-packages/rapidocr/models/

COPY convert_pdf.py /usr/local/bin/
COPY docx_styler.py /usr/local/bin/
COPY mdclean.py /usr/local/bin/
COPY watcher.py /usr/local/bin/
COPY entrypoint.sh /usr/local/bin/

RUN chmod +x /usr/local/bin/*.py /usr/local/bin/*.sh

# Create a non-root runtime user and pre-create writable dirs.
RUN groupadd -r markdawn && useradd -r -g markdawn -d /home/markdawn -m markdawn \
    && mkdir -p /data/Inbox /data/Research /data/Inbox_Failed /workspace/tmp \
    && chown -R markdawn:markdawn /data /workspace

WORKDIR /workspace

# Pipeline defaults — launchers override these with their own -e flags, but a
# bare `docker run <image> watcher` must also watch/write the mounted dirs.
ENV MARK_DAWN_INBOX_DIR=/data/Inbox \
    MARK_DAWN_OUT_DIR=/data/Research \
    MARK_DAWN_FAILED_DIR=/data/Inbox_Failed

LABEL org.opencontainers.image.title="mark-dawn" \
      org.opencontainers.image.description="Universal Document to Markdown Pipeline" \
      org.opencontainers.image.source="https://github.com/kirijin/mark-dawn" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later"

USER markdawn
RUN mkdir -p /workspace/tmp && chmod 700 /workspace/tmp 2>/dev/null || true
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["watcher"]