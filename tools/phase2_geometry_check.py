#!/usr/bin/env python3
"""P2 pure viewport geometry checks."""
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
app = (ROOT / "static/app.js").read_text()
assert 'translate(${panX * zoom}px, ${panY * zoom}px) scale(${zoom})' in app, "zoom transform order is wrong"
assert 'scale(${zoom}) translate(${panX}px, ${panY}px)' not in app, "old double-scaled pan remains"
script = r"""
const assert = require('assert');
const g = require('./static/viewport_geometry.js');
const vw = 800, vh = 500, iw = 800, ih = 500;
let p = g.clampPan(-10000, -10000, 2, vw, vh, iw, ih);
assert.deepStrictEqual(p, {x: -400, y: -250});
p = g.clampPan(100, 100, 2, vw, vh, iw, ih);
assert.deepStrictEqual(p, {x: 0, y: 0});
const image = g.viewportToImage(300, 200, 2, -40, -25);
assert.deepStrictEqual(image, {x: 190, y: 125});
const viewport = g.imageToViewport(image.x, image.y, 2, -40, -25);
assert.deepStrictEqual(viewport, {x: 300, y: 200});
const zoom = g.zoomAtPoint(1, 2, 0, 0, 300, 200);
const held = g.viewportToImage(300, 200, 1, 0, 0);
const after = g.viewportToImage(300, 200, zoom.zoom, zoom.panX, zoom.panY);
assert.deepStrictEqual(after, held);
console.log('phase2-geometry-unit-ok');
"""
result = subprocess.run(["node", "-e", script], cwd=ROOT, text=True, capture_output=True)
if result.returncode:
    print(result.stdout, result.stderr)
    raise SystemExit(result.returncode)
print(result.stdout.strip())
print("phase2-geometry-check-ok")
