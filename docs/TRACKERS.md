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

Fitting is always an explicit button, never automatic — a hand-placed gate is
what you want in the cases that matter.
