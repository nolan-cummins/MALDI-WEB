# Trackers

`app/trackers.py`. Two tracker types, both drawn on the stream and evaluated
every frame.

Trackers belong to the server session: they are kept in memory and start empty
after a restart (`trackers.json` is no longer read or written). A
characterization run restores its own tracker from its `config.json`.

## Line gate

A single line across the channel. When the mean grey along it crosses the
threshold, the gate fires — an instant detection.

## Channel array

A quad spanning the channel. Instead of firing instantly it measures each
droplet that passes through:

- **Size** — the distance between the droplet's entry and exit crossings.
- **Speed** — how far that droplet moves between frames.

Along the channel the mean grey trace is thresholded, and the excursions of
that trace are paired: an entry crossing followed by an exit crossing is one
droplet, and the pair's width is the droplet's size. A droplet is counted when
its pair **completes** — when the exit crossing appears — so at that moment
both edges are inside the channel and the width needs no clipping correction.

Detection is reported per droplet in `droplet_edges`, drawn on the plot at
each crossing. The browser canvas also draws each droplet's outline and the
channel quad; `processed.mkv` reproduces that overlay, capped at
`_OV_MAX_CONTOURS` (10) contours per frame, because the recording composes
through cv2 on the recorder thread where each contour is real work — the canvas
draws them on the GPU for free. `tracker.contours_drawn` reports how many were
actually drawn.

Set `inverted` for a channel where droplets are bright against a dark
background. It flips which side of the threshold is a droplet, and it also
extends wall detection: if no bright run is found (a plug's own edges are
the walls when one is in view), an inverted tracker also looks for a *dark*
channel.

A droplet is only detected once **both** of its edges are inside the array,
so the array must be longer than the longest droplet or plug. A plug longer
than the array is never boxed or counted, in either polarity, unless partial
detections are allowed.

## Units and flow rate

The tracker measures in frame pixels, and `data.csv` keeps those raw values
(`trk_<name>_speed_px_s`, `trk_<name>_width_px`) so they can be converted later
at any calibration. The live readout converts them: with an objective
calibrated in the camera pane's **Magnification** it shows size in µm and speed
in µm/s, and with an uncalibrated one it stays in px and px/s.

An array also reports a **flow rate**: the mean droplet velocity × the
channel's cross-section, `v × (π/4) × width × depth`.

- *Velocity* is the mean frame-to-frame advance of the droplets since the last
  reset, converted with the objective's µm/px.
- *Width* is the channel width, the mean length of the start and end gates
  (which are re-cut to the detected walls), times µm/px.
- *Depth* is **Channel depth (µm)** in the array's fields. A camera cannot
  measure it, so you enter it. It is saved with the tracker, so a
  characterization config restores it, and it is written into every
  recording's `manifest.json`.

The array's readout is a table: **Droplets**, **Size**, **Volume**, **Speed** and
**Flow rate**. Volume, speed and flow each have a unit dropdown, and your choice
is remembered in the browser:

| Row | Default | Switch to |
|---|---|---|
| Volume | nL | pL |
| Speed | µm/s | mm/s |
| Flow rate | nL/min | pL/min |

Size is the droplet's length in µm (px until the objective is calibrated).
*Volume* is that length × the same elliptical cross-section as the flow rate,
so it needs a calibrated objective and a channel depth, and is exact for a plug
that fills the channel and an overestimate for a droplet smaller than it.
Anything that cannot be computed yet shows "—", and hovering it says what is
missing.

Flow rate is shown once all of velocity, width, µm/px and depth
are known (1 µm³/s = 6×10⁻⁵ nL/min). It is the droplets' mean speed times the
cross-section, so it assumes the droplets move with the bulk flow. The
cross-section is an **ellipse** with the width and depth as its full axes
(π/4 × width × depth). The channels are semi-circular, but a depth that doesn't
match half the width would make a true semi-circle wrong, so an ellipse is the
best approximation that still honours both measurements.

## Partial detections

*Allow partial detections* (an array option) handles plugs longer than the
array:

- **Counting** moves to the start gate. A falling edge (a droplet's leading
  edge) followed by a rising edge (its trailing edge) is one detection.
  - If a falling edge is followed by another falling edge, the first is
    discarded: it was noise, or the droplet was too fast to see both edges.
  - A rising edge with no falling edge before it is also discarded; that is a
    plug already on the gate when tracking started.
  - The counter line shows how many edges were discarded. A climbing number
    means the threshold is cutting through noise.
- **Speed** comes from single edges moving along the array, so it doesn't
  need both edges of one droplet in view.
- **Size** is speed × the time the plug took to pass the gate, reported with
  `size_source: speed x gate time`. Droplets that do fit still get their
  exact width, reported separately as `avg_pair_size_px`.
- **Display:** a plug running off either end of the array is drawn with a
  dashed box, and only its visible edge gets a dot.

On the array plot, each threshold crossing gets a dot. The crossing the Edge
Action fires on is green and the opposite one is red: `rising` is a droplet's
trailing edge and `falling` its leading edge. `both` makes every dot green.

A good use for the two types together: the array upstream measures size and
speed, and a line gate at the needle tip fires on the droplet's trailing edge.
The array is a monitor; the gate is the trigger.

## Wall detection

Both types can find the channel walls and fit their ROI to them:

- **Arrays** — a *Recalibrate* button snaps the gates to the detected walls.
- **Line gates** — a *Fit to walls* button lays the gate across the channel.

Fitting intersects the two wall lines with a perpendicular through the gate
midpoint, so the result is square to the flow whatever direction the channel
runs. A failed fit leaves the geometry exactly as drawn.

An array finds its walls two ways and keeps the narrower fit. The *contour*
method follows the channel's outline along the line between the gates, so it
needs that line to run through the channel. The *profile* method rectifies the
whole corridor between the gates, finds the bright channel in each block of
columns, and fits each wall robustly, so it does not care where across the
channel you drew the gates (they only need to span it), and a stub, a droplet
or a wide channel does not throw it. Wide channels (tens of pixels) are what
the contour method alone could miss or over-measure.

**Show wall detection** (a checkbox under the array's Recalibrate button) draws
what the detection saw on the stream, so you can tell whether a bad fit is the
walls not being found or something else:

- *magenta* — the outlines of the thresholded corridor, what the contour method
  works from;
- *lime, solid* — the wall pair in use; *orange, dashed* — a method's other
  wall pair, each labelled with its width;
- *cyan dots* — where the profile fit read the channel's edges (*red*: edges it
  rejected as outliers), inside the dotted cyan strip it looked in;
- *yellow dots* — where the contour method found the bright run.

The box under it lists the width each method gave and, for a method that
failed, the reason (no bright pixels between the gates, too little contrast, the
channel outside the strip, a width outside what the gates allow, and so on). The
view updates when the gates move or you press Recalibrate; the choice is
remembered in the browser.

Fitting is always an explicit button, never automatic — a hand-placed gate is
what you want in the cases that matter.
