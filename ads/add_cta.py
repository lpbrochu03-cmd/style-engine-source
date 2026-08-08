"""Stamp a call-to-action onto a generated poster.

The posters come out of Higgsfield with the headline baked in but no way to buy.
This adds that line locally with real font rendering, which matters twice over:
it costs no credits, and an image model asked to draw a URL will quietly invent
characters -- a payment link with one wrong letter is worse than no link at all.

    python add_cta.py poster-01-see-how-you-write.png --cta "Link in bio"
    python add_cta.py poster-01-see-how-you-write.png --url buy.stripe.com/xxxx

When the live Stripe account exists, rerun with the live URL. Nothing else about
the poster changes, so the campaign stays one design.
"""
import argparse
import os
import sys

from PIL import Image, ImageDraw, ImageFont

# Straight from index.html's dark tokens, so the stamp belongs to the poster
# rather than sitting on top of it.
INK = (236, 239, 224)       # --d-ink
INK_2 = (180, 184, 164)     # --d-ink-2
AMBER = (210, 165, 76)      # --d-amber

# Segoe UI is the closest thing on Windows to the grotesque the posters render
# in. The fallbacks matter on a machine that has been cleaned up.
FONT_CANDIDATES = [
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/calibrib.ttf",
]


def load_font(size):
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def stamp(src, text, out=None, align="center", color=INK, rule=True):
    img = Image.open(src).convert("RGB")
    w, h = img.size
    draw = ImageDraw.Draw(img)

    # Everything is a fraction of the height so a 2K poster and a 1K crop get
    # the same proportions rather than the same pixels.
    size = max(18, int(h * 0.020))
    margin_x = int(w * 0.098)          # matches the headline's left margin
    baseline = h - int(h * 0.042)

    # Shrink until the line fits between the margins. A full payment-link URL is
    # about twice the width of a tidy "Link in bio", and the difference is the
    # gap between a poster and a poster with the last six characters of the URL
    # printed off the edge of it.
    max_w = w - 2 * margin_x
    font = load_font(size)
    while size > 14:
        box = draw.textbbox((0, 0), text, font=font)
        if box[2] - box[0] <= max_w:
            break
        size -= 1
        font = load_font(size)

    box = draw.textbbox((0, 0), text, font=font)
    text_w, text_h = box[2] - box[0], box[3] - box[1]
    x = margin_x if align == "left" else (w - text_w) // 2
    y = baseline - text_h

    if rule:
        # A short amber tick to the left of the line, echoing the rule already
        # under the caption instead of introducing a new shape.
        tick = int(size * 0.9)
        gap = int(size * 0.5)
        cy = y + text_h // 2
        draw.line([(x - gap - tick, cy), (x - gap, cy)], fill=AMBER,
                  width=max(2, size // 12))

    draw.text((x, y), text, font=font, fill=color)

    if out is None:
        stem, ext = os.path.splitext(src)
        out = f"{stem}-cta{ext}"
    img.save(out)
    return out, img.size


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--cta", help="literal line to stamp, e.g. 'Link in bio'")
    ap.add_argument("--url", help="a URL to stamp, shown in full so it validates")
    ap.add_argument("--out")
    ap.add_argument("--align", choices=["left", "center"], default="center")
    ap.add_argument("--bare", action="store_true",
                    help="drop the https:// for looks. Only for print, never for "
                         "anything anyone has to paste into a link field")
    args = ap.parse_args()

    if not args.cta and not args.url:
        sys.exit("Give me --cta or --url.")

    # The scheme stays on by default. A bare domain looks tidier on a poster and
    # is then rejected as "not a valid URL" by most bio and storefront fields,
    # which is a silent way to lose every click the poster earns.
    text = args.cta or args.url
    if args.url and args.bare:
        text = args.url.replace("https://", "").replace("http://", "")
    out, size = stamp(args.image, text, args.out, args.align)
    print(f"wrote {out}  ({size[0]}x{size[1]})  ->  {text}")


if __name__ == "__main__":
    main()
