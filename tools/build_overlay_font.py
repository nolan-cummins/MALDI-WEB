#!/usr/bin/env python
"""Render the canvas's overlay font into app/assets/overlay_font.png + .json.

processed.mkv draws its labels with the font the live view uses ("12px
monospace" in app.js redrawCanvas). OpenCV only has Hershey stroke fonts, and
the app has no Pillow or freetype dependency, so Chromium renders the glyphs
once into a greyscale atlas and app/overlay.py blits them, scaled. Re-run this
only to change the font:

    .venv/bin/python tools/build_overlay_font.py

Needs Playwright with Chromium (preinstalled in the dev container).
"""
import base64
import json
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "app" / "assets"
PX = 48                                   # atlas glyph size; overlay.py scales down
CHARS = "".join(chr(c) for c in range(32, 127)) + "●"   # ASCII + the flash dot

JS = """
([chars, px]) => {
  const font = `${px}px monospace`;
  const probe = document.createElement("canvas").getContext("2d");
  probe.font = font;
  const m = probe.measureText("Mg|●");
  const ascent = Math.ceil(m.fontBoundingBoxAscent);
  const descent = Math.ceil(m.fontBoundingBoxDescent);
  const adv = [...chars].map(c => probe.measureText(c).width);
  const cellW = Math.ceil(Math.max(...adv)) + 4, cellH = ascent + descent;
  const cv = document.createElement("canvas");
  cv.width = cellW * chars.length; cv.height = cellH;
  const ctx = cv.getContext("2d");
  ctx.fillStyle = "#000"; ctx.fillRect(0, 0, cv.width, cv.height);
  ctx.fillStyle = "#fff"; ctx.font = font; ctx.textBaseline = "alphabetic";
  [...chars].forEach((c, i) => ctx.fillText(c, i * cellW, ascent));
  return { png: cv.toDataURL("image/png"), ascent, descent, cellW, cellH, adv,
           family: getComputedStyle(document.body).fontFamily };
}
"""


def main():
    exe = "/opt/pw-browsers/chromium" if os.path.exists("/opt/pw-browsers/chromium") else None
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()
        page = b.new_page()
        page.set_content("<body style='font-family:monospace'></body>")
        r = page.evaluate(JS, [CHARS, PX])
        b.close()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "overlay_font.png").write_bytes(base64.b64decode(r["png"].split(",", 1)[1]))
    meta = {"px": PX, "chars": CHARS, "ascent": r["ascent"], "descent": r["descent"],
            "cell_w": r["cellW"], "cell_h": r["cellH"],
            "advance": [round(a, 3) for a in r["adv"]]}
    (OUT / "overlay_font.json").write_text(json.dumps(meta, ensure_ascii=False) + "\n",
                                          encoding="utf-8")
    print(f"wrote {OUT / 'overlay_font.png'} ({len(CHARS)} glyphs, {PX}px, "
          f"advance {r['adv'][33]:.2f})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
