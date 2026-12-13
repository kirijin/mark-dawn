#!/usr/bin/env python3
"""Render assets/markdawn-social-preview.png (1280x640) for GitHub.

Composes the existing logo.png (near-white background) on a
matching canvas with title text. Upload the PNG manually via
repo Settings -> General -> Social preview (GitHub has no
API for it).
"""

import os

from PIL import Image, ImageDraw, ImageFont

W, H = 1280, 640
INK = (35, 35, 46)
MUTED = (110, 110, 125)
FAINT = (140, 140, 155)

FONT_CANDIDATES = [
    "/usr/share/fonts/google-noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
]


def font(size):
    for path in FONT_CANDIDATES:
        if os.path.isfile(path):
            return ImageFont.truetype(path, size)
    raise SystemExit("no bold sans font found (looked for NotoSans/DejaVuSans Bold)")


def fit_font(draw, text, start_size, max_width):
    size = start_size
    while size > 10 and draw.textlength(text, font=font(size)) > max_width:
        size -= 2
    return font(size)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.dirname(here)
    logo = Image.open(os.path.join(repo, "logo.png")).convert("RGB")
    w, h = logo.size
    corners = [tuple(map(int, logo.getpixel((2, 2)))),
               tuple(map(int, logo.getpixel((w - 3, 2)))),
               tuple(map(int, logo.getpixel((2, h - 3)))),
               tuple(map(int, logo.getpixel((w - 3, h - 3))))]
    bg = tuple(sum(c[i] for c in corners) // 4 for i in range(3))

    img = Image.new("RGB", (W, H), bg)
    img.paste(logo.resize((520, 520)), (50, 60))
    d = ImageDraw.Draw(img)

    x = 620
    width = W - x - 48
    d.text((x, 215), "mark-dawn", font=fit_font(d, "mark-dawn", 130, width), fill=INK, anchor="lm")
    d.text((x, 330), "drop a document, get clean Markdown",
           font=fit_font(d, "drop a document, get clean Markdown", 46, width), fill=MUTED, anchor="lm")
    d.text((x, 415), "PDF · DjVu · Office · photos → Markdown",
           font=fit_font(d, "PDF · DjVu · Office · photos → Markdown", 36, width), fill=FAINT, anchor="lm")

    out = os.path.join(here, "markdawn-social-preview.png")
    img.save(out, optimize=True)
    print("wrote", out, img.size, "bg", bg)


if __name__ == "__main__":
    main()
