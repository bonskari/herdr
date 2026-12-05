#!/usr/bin/env python3
"""Build AgentLogos.ttf: colour (COLRv0) agent logos for the session sidebar.

Logos come from simple-icons (CC0 paths; trademarks of their owners) and are
fetched at build time. Glyphs live in Supplementary PUA-B so they never
collide with Nerd Font icons. Each agent has one glyph per status, the status
shown as a corner badge on the logo:
  U+100000 + 16*agent + 8*remote + state
  agent: 1 Claude, 2 OpenAI (Codex), 3 Gemini (Agy)
  state: 0 idle (dimmed, no badge), 1 working (yellow), 2 blocked (red),
         3 done (green)
  remote: 1 adds a blue dot in the upper left corner (session on an SSH machine)
Usage: build_agent_logos.py OUT.ttf
"""
import os
import sys
import urllib.request
import xml.etree.ElementTree as ET

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.cu2quPen import Cu2QuPen
from fontTools.pens.transformPen import TransformPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.svgLib.path import parse_path
from fontTools.ttLib.tables import otTables
from fontTools.colorLib.builder import buildCOLR, buildCPAL

AGENTS = [  # agent index, simple-icons slug, colour on a dark sidebar
    (1, "claude", (0xD9, 0x77, 0x57)),
    (2, "openai", (0xE8, 0xE8, 0xE8)),
    (3, "googlegemini", (0x8E, 0x75, 0xB2)),
]
DIM = (0x6C, 0x70, 0x86)
REMOTE = (0x89, 0xB4, 0xFA)
BADGES = {1: (0xF9, 0xE2, 0xAF), 2: (0xF3, 0x8B, 0xA8), 3: (0xA6, 0xE3, 0xA1)}
UPM, ASC, DESC = 1000, 800, -200
SIZE = 820  # logo height in font units; centred on the line


def svg_path(slug):
    url = f"https://cdn.jsdelivr.net/npm/simple-icons@latest/icons/{slug}.svg"
    root = ET.fromstring(urllib.request.urlopen(url, timeout=20).read())
    return next(el.get("d") for el in root.iter() if el.tag.endswith("path"))


def glyph(d):
    pen = TTGlyphPen(None)
    scale = SIZE / 24
    bottom = (ASC + DESC - SIZE) / 2
    # SVG y grows downwards; flip and place the 24x24 box on the baseline area.
    transform = (scale, 0, 0, -scale, (UPM - SIZE) / 2, bottom + SIZE)
    parse_path(d, TransformPen(Cu2QuPen(pen, 1.0, reverse_direction=True), transform))
    return pen.glyph()


def badge(right=True):
    """Filled circle in the lower right (status) or upper left (remote) corner."""
    pen = TTGlyphPen(None)
    r = SIZE * 0.2
    if right:
        cx = (UPM + SIZE) / 2 - r * 0.6
        cy = (ASC + DESC - SIZE) / 2 + r * 0.6
    else:
        cx = (UPM - SIZE) / 2 + r * 0.6
        cy = (ASC + DESC + SIZE) / 2 - r * 0.6
    k = 0.5523 * r
    cu = Cu2QuPen(pen, 1.0)
    cu.moveTo((cx + r, cy))
    cu.curveTo((cx + r, cy + k), (cx + k, cy + r), (cx, cy + r))
    cu.curveTo((cx - k, cy + r), (cx - r, cy + k), (cx - r, cy))
    cu.curveTo((cx - r, cy - k), (cx - k, cy - r), (cx, cy - r))
    cu.curveTo((cx + k, cy - r), (cx + r, cy - k), (cx + r, cy))
    cu.closePath()
    return pen.glyph()


def main(out):
    colours = [DIM, REMOTE] + list(BADGES.values()) + [c for _, _, c in AGENTS]
    index = {c: i for i, c in enumerate(colours)}
    glyphs = {".notdef": TTGlyphPen(None).glyph(), "badge": badge(), "remote": badge(False)}
    order = [".notdef", "badge", "remote"]
    cmap, layers = {}, {}
    for agent, slug, colour in AGENTS:
        base = f"logo{agent}"
        glyphs[base] = glyph(svg_path(slug))
        order.append(base)
        for remote in (0, 1):
            for state in range(4):
                name = f"logo{agent}_{remote}_{state}"
                glyphs[name] = glyphs[base]
                order.append(name)
                cmap[0x100000 + 16 * agent + 8 * remote + state] = name
                if state == 0:
                    paint = [(base, index[DIM])]
                else:
                    paint = [(base, index[colour]), ("badge", index[BADGES[state]])]
                if remote:
                    paint.append(("remote", index[REMOTE]))
                layers[name] = paint
    fb = FontBuilder(UPM, isTTF=True)
    fb.setupGlyphOrder(order)
    fb.setupCharacterMap(cmap)
    fb.setupGlyf(glyphs)
    glyf = fb.font["glyf"]
    metrics = {}
    for n in order:
        g = glyf[n]
        g.recalcBounds(glyf)
        metrics[n] = (UPM, getattr(g, "xMin", 0))  # lsb must equal xMin
    fb.setupHorizontalMetrics(metrics)
    fb.setupHorizontalHeader(ascent=ASC, descent=DESC)
    fb.setupNameTable({"familyName": "AgentLogos", "styleName": "Regular"})
    fb.setupOS2(sTypoAscender=ASC, sTypoDescender=DESC, usWinAscent=ASC, usWinDescent=-DESC)
    fb.setupPost()
    fb.font["COLR"] = buildCOLR(layers)
    fb.font["CPAL"] = buildCPAL([[(r / 255, g / 255, b / 255, 1.0) for r, g, b in colours]])
    # Replace atomically: a terminal that has the old file mapped must not
    # read glyphs from a file rewritten underneath it.
    tmp = out + ".tmp"
    fb.save(tmp)
    os.replace(tmp, out)


if __name__ == "__main__":
    main(sys.argv[1])
