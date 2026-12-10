# Trackers

`app/trackers.py`. Two tracker types drawn on the stream, and one test signal,
all evaluated every frame.

Trackers belong to the server session: they are kept in memory and start empty
after a restart (`trackers.json` is no longer read or written). A
characterization run restores its own tracker from its `config.json`.

## Line gate

A single line across the channel. When the mean grey along it crosses the
threshold, the gate fires — an instant detection.

## Square wave

A test signal in place of a gate, for trying out whatever a tracker sets off
(a script, Array-wise **Trigger**) without droplets. Nothing is drawn.

It reads *Offset* + *Amplitude* for *Duty* % of each *Period* and *Offset* -
*Amplitude* for the rest, with *Noise* (a standard deviation) added; all but the
times in grey levels. Threshold, Inverted, edges, the plot and Edge Action work
as for a line gate. It is sampled at each frame's capture time, so it needs a
running camera or video, its edges land on frames, and it goes through the same
pipeline latency a real gate does.

## Channel array

A quad spanning the channel. Instead of firing instantly it measures each
droplet that passes through:

- **Size** — the distance between the droplet's entry and exit crossings.
- **Speed** — how fast the droplet's edges move along the channel (see
  [Velocity](#velocity)).

### The channel is your two lines

You draw a **Start** and an **End** line across the channel. They are the two
ends of a four-sided shape; its sides join the matching endpoints. That shape is
straightened into a rectangle to read the trace, so a channel that is slanted,
or narrows along its length, is measured as drawn. Nothing is detected for you:
the first frame does not move your lines, and neither does anything afterwards.
Draw each line wall to wall (the strip it reads includes everything between the
line's endpoints, so a line that overshoots reads background as channel). It
does not matter which way you drag either line. Lines that cannot bound a
channel (they cross, or one is a pixel long) give no outline and log a warning
instead of a twisted shape.

The **Redraw** buttons replace one line and leave the other alone.
**Fit to walls** is optional: it detects the channel walls and snaps both lines
to them (see [Wall detection](#wall-detection)).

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

## Velocity

Each threshold crossing (a droplet's leading or trailing edge) is followed from
frame to frame, and its speed is the least-squares slope of its position against
time over its last 48 frames. Edges are matched to where the track predicts they
will be, so a droplet that moves further than its own width per frame is still
followed.

- **Time** is when the camera *grabbed* the frame, stamped on the capture thread
  (`frame_capture_time` in `app/state.py`), not when the tracker thread got to
  it. A tracker that is a frame behind, or polls every 2 ms, would otherwise
  time every step wrongly.
- **Why a fit, not consecutive frames.** The edge position is good to a fraction
  of a pixel. Dividing that by one frame interval of a few milliseconds is a
  speed error of hundreds of px/s, and keeping only the forward steps made the
  average read high. A fit over many frames averages the noise out. In a
  synthetic test at 500 fps the old method read 65 % high at 400 px/s and over
  600 % high at 1000 fps with a 2 ms stamp jitter; the fit stays within 1–3 %
  (`tools/velocity_check.py`).
- **The average** is over every finished edge track plus those in view, weighted
  by how long each was followed. Only motion start → end counts, and an edge
  that never moved a pixel is ignored.
- A reported speed needs an edge in view for at least three frames (or two, if it
  moved 4 px), so a droplet that crosses the whole array in fewer frames has no
  speed. At very high speeds, raise the frame rate or lengthen the array.
- Crossings within 3 px of either end of the array are not used for speed: the
  straightening is clamped there and reads fast.
- Partial mode uses the same tracks; a plug longer than the array has one edge in
  view and still gets a speed.

## Units and flow rate

The tracker measures in frame pixels, and `data.csv` keeps those raw values
(`trk_<name>_speed_px_s`, `trk_<name>_width_px`) so they can be converted later
at any calibration. The live readout converts them: with an objective
calibrated in the camera pane's **Magnification** it shows size in µm and speed
in µm/s, and with an uncalibrated one it stays in px and px/s.

An array also reports a **flow rate**: the mean droplet velocity × the
channel's cross-section, `v × (π/4) × width × depth`.

- *Velocity* is the mean droplet speed since the last reset (see
  [Velocity](#velocity)), converted with the objective's µm/px.
- *Width* is the channel width, the mean length of the start and end gates
  (your two lines, or the walls if you pressed Fit), times µm/px.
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

Both types can find the channel walls and snap their gates to them, on request:

- **Arrays** — the *Fit to walls* button snaps the start and end lines to the
  detected walls. Optional: the array works from the lines you drew.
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

**Show wall detection** (a checkbox under the array's Fit to walls button) draws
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
channel outside the strip, a width outside what the gates allow, and so on). Detection
only runs when you press Fit to walls, so the view is empty until then; the
choice is remembered in the browser.

Fitting is always an explicit button, never automatic — a hand-placed gate is
what you want in the cases that matter.

## Edge Action starts off

A new tracker has no Edge Action: the script list reads **None** and Enabled is
unticked and greyed out. Choosing a script does not arm it; tick Enabled to do
that. Saving with None stores no action at all, and the server never runs an
action that has no script. An action loaded without an `enabled` key is off.

## Filters start off

Every filter starts disabled after a restart. "Save startup default" on a
filter keeps its parameters, never whether it was on; `enabled` in `config.json`
is ignored at startup.
