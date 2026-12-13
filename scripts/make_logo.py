"""Generates Newskill's wordmark, symbol and app icons from one geometry (line style, Nerd Grove › Logos).

    python scripts/make_logo.py            # SVGs to static/logo/
    python scripts/make_logo.py --png      # additionally PNG icons to static/icons/ (needs Playwright)

Grid like the reference logos: height 164, stroke 4, capitals 2–160, small caps 100–160. The line sits on the
top edge of the small caps, starts at the right stroke of the N, is part of the letters and ends in RSS arcs.
"""
import math
import os
import sys

H = 164
STROKE = 4
TOP, BOTTOM = 100, 160            # small caps
ACCENT = {"dark": "#7cda24", "light": "#3b6d11"}
TILE_BG = "#102015"               # Nerd Grove --bg (dark)
SYMBOL_CROP = (2, 38, 182, 104)   # crop for the header symbol; the aspect ratio is also in .brand-symbol

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOGO_DIR = os.path.join(ROOT, "static", "logo")
ICON_DIR = os.path.join(ROOT, "static", "icons")


def _pl(*pts):
    return "M" + " L".join(f"{x:g} {y:g}" for x, y in pts)


def _arc(cx, cy, r, deg=50):
    """RSS arc around (cx, cy), open to the right, ±deg degrees."""
    dx, dy = r * math.cos(math.radians(deg)), r * math.sin(math.radians(deg))
    return f"M{cx + dx:.2f} {cy - dy:.2f} A{r:g} {r:g} 0 0 1 {cx + dx:.2f} {cy + dy:.2f}"


def wordmark():
    """Paths of the wordmark "Newskill" and its width."""
    p = [_pl((4, 160), (4, 2), (88, 160), (88, 2))]                 # N
    end = 404                                                        # line ends in two RSS arcs
    p += [_pl((88, TOP), (end, TOP)), _arc(end, TOP, 13), _arc(end, TOP, 27)]
    x = 104                                                          # e, top line = arrow
    p += [_pl((x, TOP), (x, BOTTOM), (x + 34, BOTTOM)), _pl((x, 130), (x + 28, 130))]
    x = 152                                                          # w hangs from the arrow
    p += [_pl((x, TOP), (x + 12, BOTTOM), (x + 24, 118), (x + 36, BOTTOM), (x + 48, TOP))]
    x = 214                                                          # s: two arcs, top line = arrow
    p += [f"M{x + 34} {TOP} L{x + 15} {TOP} A15 15 0 0 0 {x + 15} 130 L{x + 19} 130 "
          f"A15 15 0 0 1 {x + 19} {BOTTOM} L{x} {BOTTOM}"]
    x = 266                                                          # k, upper arm on the arrow
    p += [_pl((x, TOP), (x, BOTTOM)), _pl((x + 30, TOP), (x, 130), (x + 30, BOTTOM))]
    x = 312                                                          # i with a gap below the arrow
    p += [_pl((x, TOP + 14), (x, BOTTOM))]
    for x in (328, 370):                                             # l l
        p += [_pl((x, TOP), (x, BOTTOM), (x + 28, BOTTOM))]
    return p, 436


def symbol(small=False):
    """Symbol: envelope with RSS arcs coming out of it (mail in, feed out). Tip of the flap = center of the arcs.
    `small`: two wide arcs instead of three – at 16/32 px three merge into one blob."""
    mid = 90
    p = [_pl((4, 40), (112, 40), (112, 140), (4, 140)) + " Z",      # envelope
         _pl((4, 40), (58, mid), (112, 40))]                          # flap
    p += [_arc(114, mid, r) for r in (32, 66)] if small else [_arc(116, mid, r) for r in (20, 42, 64)]
    return p, 184


def svg(paths, width, color="currentColor", stroke=STROKE, pad=0, tile=None, size=None, screen_px=None, crop=None):
    """SVG text. `tile`: dark tile with approx. 22 % corners; `pad`: margin around the mark in the design grid."""
    vw, vh = width + 2 * pad, H + 2 * pad
    if tile:
        side = max(vw, vh)
        ox, oy = (side - width) / 2, (side - H) / 2
        vw = vh = side
    else:
        ox = oy = pad
    attrs = f'width="{size}" height="{size}" ' if size else ""
    box = " ".join(f"{v:g}" for v in crop) if crop else f"0 0 {vw:g} {vh:g}"   # crop: (x, y, w, h)
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" {attrs}viewBox="{box}">']
    if tile:
        out.append(f'<rect width="{vw:g}" height="{vh:g}" rx="{vw * 0.22:g}" fill="{tile}"/>')
    out.append(f'<g id="mark" transform="translate({ox:g} {oy:g})" fill="none" stroke="{color}" '
               f'stroke-width="{stroke:g}" stroke-linecap="butt" stroke-linejoin="miter">')
    # screen_px: stroke in screen pixels, no matter how large the symbol is displayed (header)
    ve = ' vector-effect="non-scaling-stroke"' if screen_px else ""
    if screen_px:
        out[-1] = out[-1].replace(f'stroke-width="{stroke:g}"', f'stroke-width="{screen_px:g}"')
    out += [f'<path d="{d}"{ve}/>' for d in paths]
    out.append("</g></svg>")
    return "\n".join(out) + "\n"


def write_svgs():
    os.makedirs(LOGO_DIR, exist_ok=True)
    wm, ww = wordmark()
    sy, sw = symbol()
    files = {
        "newskill-symbol.svg": svg(sy, sw, screen_px=2, crop=SYMBOL_CROP),         # app header, color via CSS (color)
        "newskill-wordmark.svg": svg(wm, ww),
        "newskill-wordmark-dark.svg": svg(wm, ww, ACCENT["dark"], pad=8),
        "newskill-wordmark-light.svg": svg(wm, ww, ACCENT["light"], pad=8),
        "newskill-icon.svg": svg(sy, sw, ACCENT["dark"], tile=TILE_BG, pad=sw / 4),   # README, Release
    }
    for name, text in files.items():
        with open(os.path.join(LOGO_DIR, name), "w") as f:
            f.write(text)
    return files


def _icon_svg(px):
    """Tile icon for one pixel size: mark with margin, smaller = bolder stroke (otherwise too thin)."""
    sy, sw = symbol(small=px <= 32)
    side = sw * (1.2 if px <= 32 else 1.45)           # small: the mark fills the tile almost completely
    scale = px / side
    stroke = max(STROKE, (1.5 if px <= 32 else 1.25) / scale)
    pad = (side - sw) / 2
    return svg(sy, sw, ACCENT["dark"], stroke=stroke, pad=pad, tile=TILE_BG, size=px)


def write_pngs():
    from playwright.sync_api import sync_playwright
    exe = os.environ.get("PLAYWRIGHT_CHROMIUM")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(**({"executable_path": exe} if exe else {}))
        page = browser.new_page()
        for name, px in [("favicon-16.png", 16), ("favicon-32.png", 32), ("icon-180.png", 180),
                         ("icon-192.png", 192), ("icon-512.png", 512)]:
            page.set_viewport_size({"width": px, "height": px})
            page.set_content(f'<html><body style="margin:0;background:transparent">{_icon_svg(px)}</body></html>')
            page.locator("svg").screenshot(path=os.path.join(ICON_DIR, name), omit_background=True)
        browser.close()


if __name__ == "__main__":
    write_svgs()
    if "--png" in sys.argv:
        write_pngs()
