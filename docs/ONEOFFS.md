# One-Offs

The **One-Offs** tab (right-hand panel, after Recording) holds hard-coded
programs that need more than a JSON script: their own UI, their own file
layout, and the ability to resume. Each program is one collapsible section.
The logic lives in `app/oneoffs/`. `app/main.py` only wires a program to the
pumps, the trackers and the recorder.

## LHS Spontaneous Characterization

`app/oneoffs/lhs_spontaneous.py`. This maps the stable-dripping corridor of a
pressure-driven T-junction (water main channel, oil injected at the junction)
on the P_w x P_o plane.

### Workflow

1. **Measure the corridor by hand.** At 4 water pressures, find the lowest oil
   pressure that still drips (below it, water backs into the oil inlet or the
   flow turns to co-flow) and the highest (above it, oil pushes back into the
   water inlet). Enter them as 4 rows of `P_w, P_o low, P_o high`. That gives
   the 8 blue vertices on the plot.
2. **Pick the pumps.** The water and oil channels default to Push 1 and Push 2.
3. **Generate.** Enter N (default 1000) and an optional seed. A blank seed
   picks a random one, which is shown and saved. The readout gives the mean
   nearest-neighbour spacing in mBar. The pending points are drawn red.
   Editing any vertex discards the points, so a stale sample can never be
   recorded.
4. **Choose the array tracker, the folder, and the times.** *Record* is how
   long each point records. *Settle* is how long to wait after setting the
   pressures before recording. *FPS* is the container's declared rate, the
   same as the Recording pane's. The processed encoder settings are taken
   from the Recording pane.
5. **Record.** For each point, in the generated (random) order, the runner:
   1. sets both pumps;
   2. waits *Settle*;
   3. resets the tracker;
   4. records for *Record* seconds;
   5. writes `results.json`;
   6. marks the point done.

   Recorded points turn green, and the current point has an amber ring.

The random order decorrelates slow drift and pressure hysteresis from the
pressures themselves.

**Stop** finishes the recording in flight cleanly and leaves that point
pending. Pressures stay at the last setpoint and are never zeroed, so stopping
cannot cause a backflow transient.

### Resume

**Load config** opens a file dialog on the server and fills every field and
the plot. Then **Record** carries on with the pending points. Starting into a
folder that already holds a run resumes it, but only if the corridor and the
points match. A different plan is refused rather than mixed into the same
folder. On load, a point marked done whose folder or `results.json` is missing
is re-queued. Reloading the page mid-run re-attaches to the run, because the
run lives on the server.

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
  lhs_points.csv         one row per point: P_w, P_o, done, folder, results;
                         the response-surface dataset as-is
  Pw424.1_Po400.9_20261005-142233/
    raw.mkv  processed.mkv  data.csv  manifest.json  ...   (see RECORDING.md)
    results.json         P_w, P_o, duration_s, droplet_count, arrivals,
                         avg_size_px, avg_velocity_px_s, frequency_hz,
                         P_w_read, P_o_read (pump read-back, null without hardware)
```

A point that was stopped mid-recording leaves a folder with no
`results.json`. It is not referenced by the config, and the point is
re-recorded into a new folder.

### What the results mean

These come from the live array tracker, accumulated since the reset at the
start of the point. They are not recomputed from `raw.mkv`.

- `droplet_count` is every droplet measured in the window, including those
  already in the channel when it opened.
- `avg_size_px` is the mean droplet width at completion, in rectified-profile
  pixels.
- `avg_velocity_px_s` is the mean frame-to-frame advance of the tracked
  droplets.
- `frequency_hz` is **arrivals** per second: droplets that entered after the
  first frame, over the span of frames the tracker evaluated. Droplets already
  in the channel are excluded. Otherwise a channel holding four droplets would
  add four to every window and overstate a short window's rate.

### Sampling

Rejection sampling (LHS over the bounding box, discarding what falls outside)
would break LHS stratification and return fewer than N points. Instead, the
unit square is mapped onto the corridor:

- `u` maps to P_w through the inverse of the corridor's cumulative **area**,
  so point density is uniform over area rather than denser where the corridor
  narrows.
- `v` maps to P_o as a fraction of the corridor's height at that P_w.

`u` and `v` are each split into N strata. The result is exactly N points, all
inside the corridor, and reproducible from the seed.

### Checks

```bash
python3 tools/oneoffs_lhs_check.py    # sampling, config round-trip, stop/resume, run stats
```
