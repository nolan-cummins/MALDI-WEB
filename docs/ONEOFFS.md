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

## Array-wise (hybrid)

A grid of cells on the slide. A script is run in one cell by hand, or across a
selection of cells with a different value in each. Every cell keeps a record of
what was done there, so an experiment can be found again on the slide.

`app/oneoffs/gridarray.py` holds the logic; `app/cliprec.py` the clip recorder.

### Axes

The grid lies in the stage's **X-Z** plane. Seen from the emitter, `-X` moves
the stage right (so the spots run left on the slide) and `-Z` moves it down (so
the spots run up). **Y is the slide-to-emitter distance** (`-Y` closer, `+Y`
further) and is a parameter, never a grid axis.

The canvas is to scale and always reads column 0 to N left to right, whichever
way the columns run: it is the slide held with the triangle marker top-left.
Rows follow the stage, so with `-Z` the later rows are higher up. A blue ring
marks the cell under the emitter. Each automatic run's cells sit inside a thin
purple outline; hovering a cell lights its latest run's outline and names the
run in the readout.

**3D** (top right of the canvas) switches to an isometric view, all axes to one
scale. The dashed amber plane is the original: flat, at the origin's Y. The blue
one is the actual: the slide now, at the stage's Y and tilted by the gaps. The
orange box is the emitter, to scale: 200 µm wide and 1 mm long (a stand-in), over
the cross, its tip Gap c0 from the original plane. Without Gap c0 its distance is
not known, so it is faint and touches the slide. Clicks and selection work on the actual plane. Both views
follow the stage at 30 Hz.

**Slide tilt.** A slide that is not square to the emitter changes the gap
across the columns. Measure the emitter-to-slide gap at column 0 and at the last
column and enter them as **Gap c0** and **Gap last col** (then Apply grid). Y
is then corrected along a straight line between the two, so every column keeps
the column-0 gap (300 and 150 µm: +150 µm of Y at the last column, +75 at the
middle one):

- **Move to** moves Y by the change in tilt from where the stage is, so the
  gap you set by hand is kept.
- In Auto, with a value in the `Y (µm)` row, Move to and a double-click move Y
  to the cell's planned Y as well (from the origin's Y), as a run would.
- **Automatic** cells add it to their Y target, and every absolute Y move in
  the script (`move_abs`, `move_wait` on `y`) is shifted by it, in that move's
  unit. Relative moves are left alone. Each run records `tilt_um`.
- Manual runs shift the script's absolute Y moves the same way; markers add the
  tilt at their start.
- With a workspace marked, both gaps are the ones at its left and right edges as
  drawn, not at the cells. Apply grid works out the gap at column 0 and at the
  last column along the line between them (the message says what they come to),
  and those are what `grid_data.json` holds and what kV/cm uses.
- Blank gaps: no correction.
- X, Y and Z always move together. Y is quick, so a move closer can close the
  gap while the stage is still over the cell it is leaving: leave room for that
  on a tilted slide.

Distances are in microns. They become stage steps through **µm / step** in the
Stage tab (default 0.62, one value for all axes, kept in `config.json` as
`stage_calibration.um_per_step`).

### Workflow

1. **Folder.** The Recording tab's Folder is the workspace. `grid_data.json`
   lives there, one grid per folder, and loads when the folder is chosen.
2. **Set origin.** Stores the stage's X, Y, Z as cell 0,0. This is a soft
   origin: the stage's own zero is not touched.
   Or mark a [Workspace](#workspace) instead, and Apply grid centers the array
   in it: no Set origin needed.
3. **Directions, pitch, columns, rows, Apply grid.** The total width is shown
   under the grid and the total height on its left. **Reset grid** clears the
   grid and origin; a file with runs or markers is first kept as
   `grid_data_<time>.json`.
4. **Click a cell** for its details; **Move to** (under Apply grid), or a
   double-click on the cell, moves X and Z there.
5. **Run Script** (Manual) runs the chosen script in the selected cell. The
   stage must be at the cell.

The details list every call with its time, including waits:

| time | cmd | target | value |
|---|---|---|---|
| 1:23:30.120 | set_pressure | 2 | 600 |
| 1:23:30.121 | wait | -- | 250 |

A `*` after a command means the hardware did not take it (absent, or it
refused). Rows the run issued itself, not the script, are tinted.

### Automatic

The switch at the top right of the script box turns Manual into Auto.

- **Select cells** on: click toggles a cell, a drag selects a rectangle, a row
  or column number toggles its line. Off: a click inspects a cell. Selected
  cells are red; cells with a finished run are green and are skipped by drags,
  lines and All (a click on one asks first). Before you click, the cells it
  would change are shaded: red to add, dark to remove. A double-click moves
  the stage and leaves the selection as it was.
- **Script.** Auto lists every script; templates are marked `~` (see
  [script variables](CONSOLE.md#script-variables)).
- **Values.** One row per variable, plus `Y (µm)`: the value at a cell is
  `Start + (per col x column) + (per row x row)`. Hover a cell to see its
  values at the bottom right of the grid. Click one (Select cells off) to see
  the exact calls it will get, greyed.
- **Y as a field.** The switch above Y changes it from `µm` to `kV/cm`. Enter
  the **kV** on the supply (the app does not control it) and **Gap c0**, the
  emitter-to-slide distance at the origin's Y (then Apply grid). The field is
  estimated as `kV / (Gap c0 + Y)`, so each cell's Y is `kV / field - Gap c0`.
  The line under the switch gives the distances that comes to; look at it before
  starting, since a high field is a small distance. Each unit keeps its own
  values. In LHS, Min and Max are then kV/cm. Each run records `field_kv_cm` and
  `kv`; the `auto_runs` entry, `field` (`kv`, `gap_um`, the ramp in kV/cm).
- **Steps or Range.** *Steps* is Start, + / col, + / row. *Range* goes from one
  value to another, spread over the grid's columns, its rows, or all its cells
  (row by row). For Y, in either unit.
- **LHS** (the tab beside *Ramp*). Instead of stepping values by column and
  row, a Latin hypercube spreads them over the selection. Tick **Vary** for
  each variable (and Y) to map, with its Min and Max; one not ticked stays at
  Min. **Replicates** is how many cells each point gets, so the design has
  `selected cells // replicates` points; the remainder are left out (the
  readout says how many). Every varied axis is cut into that many strata with
  one point in each; of 30 such designs the most spread out (largest smallest
  distance) is kept, up to 500 points. Points and replicates are dealt to cells
  at random, so neither a cell's place on the slide nor when it is visited
  follows its values. Variables used as a channel or loop count are rounded.
  **Generate** makes the design and fills in the **Seed** (blank: random);
  same cells, settings and seed give the same design. Hover a cell for its
  point and values. Changing the selection, the script or a field needs
  Generate again before Start.
- **Trigger** (the tab beside *LHS*). A tracker moves the stage; see
  [Trigger](#trigger).
- Non-programmable variables of the script (see
  [CONSOLE.md](CONSOLE.md#non-programmable-variables)) are listed greyed in
  both tables and recorded with every cell.
- **Order.** Row by row or column by column; Serpentine reverses every other
  line.
- **Waits.** They add, so none hides another: every cell gets *Cell wait*; a
  move to another row adds *+ Row*; a move to another column adds *+ Column*.
  *Settle* is waited on arrival, before the script. The line under the fields
  says what that comes to.
- **Speed / Accel.** Applied to all axes for the run and put back after.
- **Start Scripts** runs the selection. The whole plan is checked first: if any
  cell would get a value the script cannot take (a negative pressure, say),
  nothing moves.

Per cell: move (X, Y and Z together) and wait until the stage reports it is exactly
on the target (the stage reports about 4 times a second once it stops, so this
can add up to a quarter second to the travel);
settle; script; wait. Tracker script actions are held off while a job runs.

### Trigger

For droplets that make themselves: the pumps run on, untouched, and each oil
plug moves the stage to the next cell. Water, oil, move, water, oil, move.

Per cell: arrive; wait until the chosen **Tracker** changes the way **Move on**
says (*Rising*: the gate turns active); wait **Delay**; run the script, if one
is chosen; move on. The cell order, Y values, Speed, Accel and Split recording
are as for a ramp; Settle and the cell waits do not apply.

- Use a line gate close to the tip. A gate that already shows oil on arrival
  does not fire: it must see water first.
- **Delay** is the time the plug needs to flow from the gate to the tip. It is
  counted from the capture of the frame that showed it, so the camera and
  tracker latency is inside it. A script's `pred_wait` uses the same clock.
- **Min gap** ignores triggers that soon after the last (threshold flicker).
- The script may be left out. Variables take the ramp table's values.
- **Stop** zeroes the pumps as always, unless *Stop keeps pumps on* is ticked.
  A failure zeroes them either way. A run that finishes leaves them alone, so
  droplets keep landing on the last cell: give it a spare one.

To test without droplets, use a [square wave](TRACKERS.md#square-wave) tracker.
The cells it visits are recorded as runs, like any others.

The line under the fields says whether the stage is quick enough:

| | |
|---|---|
| react | plug seen (frame capture) to move ordered; includes Delay and the script |
| travel | move ordered to arrived; the arrival is noticed up to ~60 ms late |
| plug | how long the oil took to pass the gate |
| spare | plug + Delay - react - travel. Below 0: water reached the tip before the stage stopped. Raise Speed or Accel |
| missed | whole plugs that came while the stage was not waiting in a cell; not acted on |

Each cell's run keeps its own in `trigger`, with the times (`t_frame_ns`,
`t_seen_ns`, `t_move_ns`, `t_arrived_ns`, `t_clear_ns`); the `auto_runs` entry
keeps `trigger` (settings), `trigger_stats` and `trigger_edges`: every edge as
`[frame perf_counter_ns, 1 active / 0 not]`, matching `data_frames.csv`.

**Start & end at markers** (on by default): the run starts at the inside corner
of the marker nearest its first cell and ends at the one nearest its last. *Go
to start* moves there; tune the flow, then *Start*. The next plug at the start
point sends the stage to the first cell, as a cell's plug sends it on. After
the last cell's plug the stage goes to the end point, and the rest of the flow
lands on that marker. Neither way crosses a cell: straight from a corner cell,
else out of the array first and along it (a cell inside the array is refused).
The preview draws them, S and E, dashed.

*Go to start* and *Go to end* are there for Ramp and LHS too (no script
needed; LHS once its variables are set): the same marker corners, at the first
and last cell's Y, drawn as S and E without a path. Those runs do not go there
themselves; it is for tuning the flow on a marker before Start.

**Split recording** with a trigger is one continuous recording cut in clips:
each cut is the first opposite edge after a plug (the water back), so a cell's
clip is its drop and then the plug that ends it. The next clip takes over on the
same frame. Each run keeps `clip_start_edge_ns` and `clip_end_edge_ns`; each
`clip.json` keeps `start_edge_frame_ns`, `end_edge_frame_ns` and `plug_frame_ns`,
and every edge is in the clip's `data.events.jsonl` (`trigger_edge`). The last
clip waits up to 10 s for its water; then it is closed anyway (`last_cut`).

### Several arrays

*Arrays*, *Margin* and *Spacing*, then **Lay out arrays**: that many copies of
the grid, each with its own four markers, side by side along the workspace's
longer side, centred, at least Margin in from its edges and Spacing apart
(markers included). The workspace can be two opposite corners. The array size
comes from the marker fields (Offset, Length, Thickness), so set those first.
Y is the stage's now; the gaps are taken at the workspace's edges.

The numbered buttons pick the array everything works on: cells, runs, Move to,
Go to start. The others are drawn dimmed and numbered. **Spray markers** does
every array's unsprayed markers. Each array's run ids end in `_a1`, `_a2`, ...
In `grid_data.json`, the active array's `grid`, `cells` and `markers` are at the
top as before; the others wait in `arrays.parked`. Apply grid is refused while
arrays are laid out; lay them out again or Reset grid.

The marker fields' **Defaults** are the 7 Dec run's: offset 1000 µm, length
1000, thickness 200, hatch 50, 500 µm/s, 400 mBar on pump 1.

### Workspace

Jog to three corners of the area you can print on and press a number at each, in
any order; the fourth is worked out (a hollow dot; press it to set it by hand).

With **Center in workspace** ticked, Apply grid puts the array in the middle, at
the Y the stage is at when you press it. The origin readout then gives the
workspace's bottom-left corner, as drawn, and how far cell 0,0 is from it. An
array that already has runs or sprayed markers stays where it is (so it can
grow), unless the change starts a new grid anyway. Set origin unticks the box;
marking a corner ticks it.

The preview
outlines it, with the emitter as a cross, and the line beside it gives its size
and the room left around the outer cells (left, right, top, bottom as drawn):
that is what the markers' Offset + Thickness has to fit in. Cells outside are
crossed, and a run or marker outside asks before it starts. *Show all* off
zooms in on the array. It is kept in `grid_data.json` (`workspace.corners`, in
stage steps, so zeroing the stage invalidates it) and survives Reset grid.

### Stop

Stop, and any failure (a script error, a stage that never arrives), does the
same thing in this order: stop the script, **zero every pump channel**, stop
the stage where it is. Nothing is re-zeroed and nothing moves. The cell in hand
is recorded as stopped and stays pending; the zero orders are in its timeline.

### Re-runs and editing the grid

- A cell that has a finished run asks before another; the new run is added to
  its record. Nothing is overwritten.
- **Load script** / **Load auto settings** on a past run puts back what it
  used (the script; or the script, values, order, waits, speed and split).
- Growing the grid keeps every cell. Changing the origin, a direction, the
  pitch or µm/step under recorded cells asks first, then archives the file as
  `grid_data_<time>.json` and starts a new grid.

### Record

Unticked, a run is a test: it moves and sprays the same, but makes no clips and
logs nothing. No cell or `auto_runs` entry is written, finished cells are not
asked about, and the selection is kept for the next try. The Start button says
Test. It is ticked again after a page reload. Alignment markers, and a normal
recording started with the Record button, are not affected.

### Split recording

Unticked, nothing is recorded by the one-off (a normal recording running at the
time is noted in each run). Ticked, each cell gets its own clip:

```
<folder>/
  grid_data.json
  run_<time>_auto/            or run_<time>_manual/
    clip_0001_r0c0/
      raw.mkv  raw.frames.csv
      data.csv  data_frames.csv  data_hardware.csv  data.events.jsonl
      clip.json
```

- Manual: the clip covers the script, start to end. Auto: from arrival until
  just before the stage leaves, so the waits are recorded too.
- **No dead time.** The next clip's encoder is started ahead of time and
  idles. Opening and closing a clip is a switch on the capture thread; a
  finished clip encodes in the background while the run goes on. Only travel
  separates clips. (The first manual run after ticking the box waits once for
  its encoder to start.)
- A clip is a normal session folder without `processed.mkv`, so
  `tools/align_session.py` reads it as-is. `data_frames.csv` has
  `perf_counter_ns` for every frame (the grab time); `data_hardware.csv` has
  the pump and stage read-back at 100 Hz, while the clip is open.
- **The run never waits for the recorder.** If frames ever outrun memory they
  are dropped and counted; the clip is marked lossy, in `clip.json`, in the
  run, and with a `!` on the cell.
- Split recording and the Record button are one or the other.

### Alignment markers

An L at each corner of the grid, to find it under a microscope. The corner
sits *Offset* outside the corner cells; each leg is *Length* long and runs back
along the grid's edge. Per corner: move to the end of one leg, set *Pump* to
*Pressure* (required: at 0 nothing would spray, so it is refused), travel to the corner and on to the end of the other leg, then put
the pump back to what it was. The corner drawn top-left (first column; first
row for `+Z`, last row for `-Z`) also travels back to where it started, closing
the L into a triangle: hold the slide with the triangle top-left and it matches
the canvas. Markers are drawn at their real place and size, red until sprayed,
green after. Click one for its timeline or to respray it.

- **Thickness** hatch-fills each marker: the L is repeated every **Hatch**
  microns, outward from Offset, as one unbroken path, and the top-left one's
  corner is filled solid (legs of at most 1.3 x Offset, to stay off the corner
  cell). 0 is the single line described above.
- **Speed** (µm/s) applies only while spraying; the trips between markers are
  at stage speed. The time beside the button is for the markers still to do.

### Text

**Grid / Text** at the top switches to spraying a word ("Texas" until changed)
in the middle of the workspace, with the markers' Thickness, Hatch, Speed, Pump,
Pressure and Y. It needs the workspace's corners, not a grid.

- **Height** is bottom to top of the whole word, line thickness included.
- It reads the right way round on the sprayed side, whichever way the columns
  go, and the preview in Text is seen from the emitter.
- Each pen stroke is one path: the stage goes there at stage speed, the pump
  comes on, and it goes back to its previous setpoint at the end. X and Z are
  given speeds that make slanted lines straight. With Speed blank the text is
  drawn at 1000 steps/s at most, for the same reason.
- Y is the origin's plus **Y** (with the tilt), as for markers; with no grid, the
  stage's own Y plus **Y**.
- It asks first when it would leave the workspace, cover cells that have runs,
  or go over a text already sprayed. Starting again sprays the whole word.

### Image

**Image** sprays a spot pattern made in slidesplitter's pattern page: each spot
gets its number of pulses. **Load pattern** takes its spot export (`.json`) or
its project (`.pattern.json`, spots put in the export's printing order).

- The image's box goes in the middle of the workspace, right side up as seen
  from the emitter (right is +X, down is +Z). Show all off zooms in on it.
- The preview has three views. **Speckle**: slidesplitter's deposit preview
  (each pulse a spray of dots, with the file's speckle settings; the `.json`
  export has no dot spacing, so 8 µm). **Spots**: each spot at the pattern's
  diameter, brighter with more pulses. **3D**: the spots on the tilted slide.
  Sprayed spots turn green in all three. The wheel zooms (any mode, up to
  32×), Ctrl- or middle-drag pans.
- Spots are sprayed in the file's order: nearest first from the top-left (the
  `.pattern.json` is put in that order on load). Each spot gets all its pulses
  before the stage moves on.
- While it sprays, a bar shows the pulses done, with the time so far and the
  time left at the rate so far.
- Stopped part way (Stop or an error), **Resume n/N** carries that spray on
  from the spot it was on, with its own settings, spot places and Y: the spot it
  stopped on gets all its pulses again. Spray image starts the whole pattern over.
- `assets/patterns/` has the IMG_0091 pattern (export, CSV, project) to try.
- **Pulse width** and **Delay** come from the file and can be changed. Each
  pulse: pump to **Pressure** for the pulse width, back to its previous
  setpoint, then the delay. The message flags a Pressure other than the one the
  pattern was made for.
- Y and tilt as for text: set **Gap c0** and **Gap last col** and Apply grid,
  and Y follows the tilt along X. With no grid, no tilt (the message says so).
- The time estimate is pulses × (width + delay), plus every move at the stage's
  speed and acceleration, plus 0.1 s per spot (a guess for arrival checks).
- It asks first as text does. Starting again sprays the whole pattern.

### `grid_data.json`

Rewritten whole on every change. During an automatic run the writes wait for
the next stage move (travel time), so they never stretch a cell; the run's end
writes everything.

- `grid`: origin (steps), directions, pitches, rows, columns, µm/step.
- `auto_runs`: one entry per automatic run with everything it was started with
  (script and its body, `design` (`ramp` or `lhs`), per-variable start and
  increments and Y for a ramp, or `lhs` for an LHS: ranges, replicates, seed,
  `points`, `assign` (cell to `[point, replicate]`) and `unused`; the
  script's `non_programmable_variables`, order, waits, stage, split, cells in
  visiting order, status).
- `cells.<rRcC>.runs[]`: mode, script, the script as run (numbers in), the
  variable values (non-programmable ones included), `lhs_point` and
  `replicate` for an LHS run, target and actual stage position, status, `steps`
  (`t_ns`, `cmd`, `target`, `value`, `sent`), `t_start_ns`, `t_end_ns`, and for
  automatic runs `t_move_ns`, `t_arrived_ns`; with split recording
  `t_clip_open_ns`, `t_clip_close_ns`, `clip`, `clip_state`, `lossy`.
- `markers`: the settings and each corner's path and timeline.
- `texts`: each text sprayed: its settings, strokes (path, done) and timeline.
- `images`: each pattern sprayed: its settings, `spots` (`[x, z steps,
  pulses]` in order), `done` (spots finished), `y_steps`, `pulses_ns` (`[spot,
  on, off]` per pulse) and `resumes` (`done`, time, status before) if resumed.

Every time is `perf_counter_ns`, the clock `data_frames.csv` uses.
`perf_counter` restarts with the server, so each run carries a `clock` pair
(`perf_counter_ns`, `unix_time`) read together: wall time =
`unix_time + (t_ns - perf_counter_ns) / 1e9`.

### Checks

```bash
python3 tools/oneoffs_grid_check.py          # logic, offline (fake stage, pumps, scripts, clock)
python3 tools/oneoffs_grid_server_check.py   # through the API of a running server with NO hardware
```

The second moves the stage and sets pressures, so it refuses to run when a
stage or pumps are connected. Give it a server of its own that cannot reach
them (a second server would otherwise attach to the live pumps):

```bash
uv run maldi-web --no-hardware --port 8799
python3 tools/oneoffs_grid_server_check.py http://127.0.0.1:8799
```
