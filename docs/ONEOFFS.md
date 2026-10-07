# One-Offs

The **One-Offs** tab (right-hand panel, after Recording) holds hard-coded
programs that need more than a JSON script: their own UI, their own file
layout, and the ability to resume. Each program is one collapsible section.
The logic lives in `app/oneoffs/`. `app/main.py` only wires a program to the
pumps, the trackers and the recorder.

## Spontaneous Characterization

`app/oneoffs/lhs_spontaneous.py` (the module and its `lhs_*` file names keep
the original name so existing runs still load). This maps the stable-dripping corridor of a
pressure-driven T-junction (water main channel, oil injected at the junction)
on the P_w x P_o plane.

### Workflow

1. **Measure the corridor by hand.** At 4 water pressures, find the lowest oil
   pressure that still drips (below it, water backs into the oil inlet or the
   flow turns to co-flow) and the highest (above it, oil pushes back into the
   water inlet). Enter them as 4 rows of `P_w, P_o low, P_o high`. That gives
   the 8 blue vertices on the plot. You only judge each of these yes/no
   ("is this a good vertex?") by eye; nothing is measured at this step. They
   are characterized by the run itself (step 5).
2. **Pick the pumps.** The water and oil channels default to Push 1 and Push 2.
3. **Generate.** Pick a design (default *Space-filling (CVT)*, see
   [Sampling](#sampling)) and whether to *Include boundary* (on by default),
   then enter N (default 1000) and an optional seed. A
   blank seed picks a random one, which is shown and saved. The readout gives
   the minimum and mean spacing between points and the largest gap, all in
   mBar. The pending points are drawn red.

   N is the size of the sample. The run list is the **8 vertices followed by
   the sample**, so it is N + 8 points, except that a sample point that lands
   on a vertex (the boundary design puts one on every vertex) is not repeated:
   with *Include boundary* the run is exactly N.
   Editing any vertex discards the points, so a stale sample can never be
   recorded.
4. **Choose the array tracker, the folder, and the times.** *Record* is how
   long each point records. *Settle* is how long to wait after setting the
   pressures before recording. *FPS* is the container's declared rate, the
   same as the Recording pane's. The processed encoder settings are taken
   from the Recording pane.
5. **Record.** The runner takes the 8 vertices first (low then high at each
   water pressure, lowest water pressure first), then the sample in its
   generated (random) order. Every point, vertex or not, goes through the same
   steps:
   1. sets both pumps;
   2. waits *Settle*;
   3. resets the tracker;
   4. records for *Record* seconds;
   5. writes `results.json`;
   6. marks the point done.

   Recorded points turn green, and the current point has an amber ring. A
   vertex is blue until recorded, then green with a blue ring.

The random order of the sample decorrelates slow drift and pressure hysteresis
from the pressures themselves. The vertices are deliberately not shuffled in:
they come first, so the corridor's edge is characterized before anything else.
A resume keeps that rule, so vertices still pending are always recorded before
the rest. A config saved before vertices were recorded has none; it loads and
resumes as it was.

**Stop** finishes the recording in flight cleanly and leaves that point
pending. Pressures stay at the last setpoint and are never zeroed, so stopping
cannot cause a backflow transient.

### Save and resume

**Save config** writes the plan's `config.json` (and `lhs_points.csv`) into
the Folder without recording anything; with no folder set it asks for one
first. Saving into a folder that already holds the same plan updates its
settings and keeps every point's done flag; a different plan there is refused.

**Load config** opens a file dialog on the server and fills every field and
the plot. Then **Record** carries on with the pending points. Starting into a
folder that already holds a run resumes it, but only if the corridor and the
points match. A different plan is refused rather than mixed into the same
folder. On load, a point marked done whose folder or `results.json` is missing
is re-queued. Reloading the page mid-run re-attaches to the run, because the
run lives on the server. Trackers only last for one server session, so
after a restart the run's tracker is gone; loading the config re-creates it
from the settings saved in `config.json` and selects it.

The folder and file pickers are native dialogs opened **on the server**,
because the server writes the files. If no dialog is available (for example a
headless box), type the path into the Folder field. *Load config* then reads
`config.json` from that folder.

### Files

```
<folder>/
  config.json            the whole plan: pumps, vertex rows, polygon, N, seed,
                         method, record settings, tracker snapshot, every point
                         with its done flag and results; plus a `sessions` log
                         of each start/resume
  lhs_points.csv         one row per point: kind (vertex / sample), P_w, P_o,
                         done, folder, results;
                         the response-surface dataset as-is
  Pw424.1_Po400.9_20261005-142233/
    raw.mkv  processed.mkv  data.csv  manifest.json  ...   (see RECORDING.md)
    results.json         kind, P_w, P_o, duration_s, droplet_count, arrivals,
                         avg_size_px / avg_size_um (+ size_source),
                         avg_pair_size_px / _um, avg_velocity_px_s /
                         avg_velocity_um_s, frequency_hz (+ frequency_method),
                         magnification, um_per_px, channel_width_px / _um,
                         depth_um, flow_rate_um3_s, flow_rate_nl_min,
                         partial_discards, P_w_read, P_o_read
                         (pump read-back, null without hardware)
```

A point that was stopped mid-recording leaves a folder with no
`results.json`. It is not referenced by the config, and the point is
re-recorded into a new folder.

### What the results mean

These come from the live array tracker, accumulated since the reset at the
start of the point. They are not recomputed from `raw.mkv`.

- `droplet_count` is every droplet measured in the window. In the default
  mode this includes droplets already in the channel when the window opened.
- `avg_size_px` is the mean droplet size in rectified-profile pixels.
  `size_source` says how it was measured. `pair width` is the exact distance
  between both edges. `speed x gate time` is used in partial mode (see
  [TRACKERS.md](TRACKERS.md)). `avg_pair_size_px` always holds the exact pair
  widths, where any droplet fitted inside the array.
- `avg_velocity_px_s` is the mean frame-to-frame advance of the tracked
  droplets.
- **Units.** Every size and velocity is given twice: in px as the tracker
  measured it, and in µm and µm/s (`avg_size_um`, `avg_velocity_um_s`) at the
  `um_per_px` of the objective in use (`magnification`), both stated in the
  file. The µm values are `null` if that objective has no µm/px. The recording's
  `data.csv` keeps the raw px values, so you can reconvert at another
  calibration. The objective cannot be changed while a run is going.
- `flow_rate_um3_s` and `flow_rate_nl_min` are the mean velocity × the
  elliptical cross-section π/4 × channel width (`channel_width_um`, the gate
  length) × the array tracker's **Channel depth** (`depth_um`), see [TRACKERS.md](TRACKERS.md#units-and-flow-rate).
  They are `null` unless the objective is calibrated and a depth is set.
  `avg_volume_nl` is the mean droplet length × the same cross-section, under the
  same conditions.
- **Tracker is optional.** With *Tracker* set to "None (record only)" the run
  still sets pressures and records every point; `results.json` then carries the
  pressures, the objective and `null` for every measurement. The first array
  tracker is preselected until you choose.
- `frequency_hz` counts **arrivals** only: droplets that entered after the
  first frame. Droplets already in the channel are excluded; otherwise a
  channel holding four droplets would add four to every window. With 3 or more
  arrivals, the rate is (n − 1) intervals divided by the time from the first
  arrival to the last (`frequency_method: inter-arrival`). That avoids the
  bias from where the window happens to start and stop. With fewer, it falls
  back to arrivals per window, which is coarse. For long, slow plugs, set the
  record time so that at least 3 pass.

### Sampling

There are two designs. Both map the unit square onto the corridor through its
cumulative **area**, so each gives exactly N points, all inside the corridor
and uniform over its area, and both are reproducible from the seed.

- **Space-filling (CVT)**, the default, is a centroidal Voronoi tessellation:
  each point is the centroid of the region nearest to it. That is Lloyd's
  iteration (k-means, via OpenCV) on a dense uniform sample of the corridor,
  starting from an LHS. The spacing is close to hexagonal, with no clumps and
  no holes. It takes a few seconds for N = 1000 and accepts N up to 5000.

  **Include boundary** (on by default). A plain CVT keeps every point about
  half a spacing inside the corridor, so the measured edges, often where the
  response changes fastest, are never sampled. With the option on, points are
  first spaced along the outline at the interior's spacing, every one of the 8
  vertices included, and held fixed as Voronoi generators. Lloyd's iteration
  then moves only the interior points, so they arrange themselves around the
  boundary row. On the check corridor at N = 1000, about 15 % of the points
  land on the outline and the largest gap drops from 13.7 to 11.8 mBar. Below
  the N an interior needs (single digits), it falls back to the plain CVT.
- **Latin hypercube** stratifies each axis separately. In 2-D, though, the
  joint placement is random, so it clumps. LHS earns its keep in higher
  dimensions, where some factors may turn out inactive and a design that
  projects onto every axis without collapsing is worth having. Here both
  pressures matter.

The two designs on a real corridor at N = 1000 (mBar):

| | min spacing | mean spacing | largest gap |
|---|---|---|---|
| plain random | 0.5 | 8.0 | 32.5 |
| LHS | 0.9 | 8.3 | 35.5 |
| maximin LHS (best of 300) | 1.3 | 8.1 | 41.9 |
| **CVT** (as shipped) | **7.7** | **13.8** | **15.2** |

Don't judge coverage by mean nearest-neighbour spacing alone: clumps
*shorten* it, so a clumped design looks finer than it is. The largest gap is
the figure that matters for a response surface. Spacing scales as 1/√N, so
halving the spacing takes 4x the points.

Points are recorded in a shuffled order, whichever design generated them.

### Checks

```bash
python3 tools/oneoffs_lhs_check.py    # sampling, config round-trip, stop/resume, run stats
```

## On-Demand Deposition (manual)

Deposits alternating water and oil droplets onto a slide. The operator writes
the moves, pressures and waits as ordinary scripts; this one-off gives them
five buttons, two trackers for feedback, and an optional loop that chains the
scripts so the scheme can be tested before it is automated.

### Buttons

Push water, Push oil, Generate droplet, Move stage (water), Move stage (oil).
Each has a dropdown of every saved script and simply runs the chosen one. A
button turns into **Stop** (greyed) while its script runs; pressing it again
stops the script. Scripts run one at a time, so the other buttons are disabled
meanwhile.

*Push water* is the line straight to the emitter, so it pushes whatever is
there, oil or water, out. *Generate droplet* acts on the oil channel and the
water together; that is more than one pulse, which is why it is a script.

### Trackers and readout

- **Droplet (array)**: an array tracker at the T-junction. The panel shows the
  last droplet's size (µm when the objective is calibrated, else px), its volume
  (nL, from the tracker's channel depth, so it needs the depth set) and the mean
  of the last five.
- **Tip (line)**: a line tracker at the emitter tip. Light reads as **water**
  and dark as **oil**; *Invert* swaps them. The reading must hold for the
  **debounce** before the badge (or the loop) believes it.

### Loop

One button starts and stops it. Every cycle reads the tip first, so it works
from either state:

| Stage | Does |
|---|---|
| Check tip | Reads what is at the emitter now (`S0`: water or oil) |
| Generate droplet | Runs the Generate script, waits *settle after generate*, then reads the droplet size and volume |
| Push water | While the tip still reads `S0`: runs Push water, waits *settle after push*, reads again |
| Move stage | `S0` water: Move stage (oil). `S0` oil: Move stage (water) |

The next cycle reads the opposite state, so deposits alternate. The strip
highlights the current stage. The loop stops with a message when the tip has not
flipped after **max pushes** or **timeout**, or when a stage has no script
chosen. Pressing the button stops it at any moment, including mid-script;
pressures are left where they are.

| Setting | Default |
|---|---|
| Debounce (ms) | 100 |
| Settle after generate (ms) | 500 |
| Settle after push (ms) | 300 |
| Max pushes | 10 |
| Timeout (s) | 60 |

### Results beside the recording

While a recording is running, the loop also writes `deposition_results.json`
and `deposition_results.csv` into the recording's session folder, rewritten
after every cycle (so they are complete at any moment). Nothing is written when
no recording is running, and a recording started mid-loop holds only the cycles
deposited after it began. They are not shown in the UI.

Each row has the table's readout (cycle, phase, pushes, droplet size in px and
µm, volume) plus:

- **x, y, z**: the stage position when the droplet was deposited, taken after
  the push stage and before the stage moves away. It is the stage's reported
  position, or its last commanded one when no stage is connected.
- **Pressures**: the CSV has each pump's peak setpoint during Generate
  (`P1_generate_peak_mbar`, …) and its setpoint at the moment of deposit
  (`P1_at_deposit_mbar`, …). The JSON also has `pressure_commands`, every
  `set_pressure` issued during the cycle's generate and push stages, with the
  time into the cycle and whether the pump accepted it.
- `deposited_at`, as an ISO time and a unix time, to line a row up with the video.

### Save / Load

**Save** opens a file dialog in the recording folder; type the config's name
there. **Load** opens one too. The `.json` holds the five script choices, both
trackers, the invert toggle and the timings. A script or tracker that no longer
exists is left empty on load, with a note. The working copy is also kept in the
browser, so the page comes back as left.

### Checks

```bash
python3 tools/oneoffs_deposition_check.py          # the loop, offline (fake scripts, trackers, clock)
python3 tools/oneoffs_deposition_browser_check.py  # the pane, against a running server
python3 tools/deposition_results_check.py          # results files beside a recording, against a running server
```
