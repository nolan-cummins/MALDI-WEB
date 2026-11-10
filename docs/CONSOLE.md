# Console

## Commands

The console accepts either a single command or a list of them, as JSON, or in
the shell-like `command key=value` form:

```
move_abs x=10 y=4.5 speed=1000
[{"cmd": "wait", "ms": 250}, {"cmd": "set_pressure", "idx": 0, "value": 30}]
```

Every command is declared in `app/commands.py` with a summary and typed params,
and validated before it runs. That registry is also what the console uses for
completion and error messages. The registry is exposed at `/api/commands`.

The same commands run inside JSON scripts (Scripts tab).

### Waits

`wait` and `pred_wait` do not end early. `asyncio.sleep` alone can, by up to
one 15.6 ms tick of the Windows clock (a 30 ms wait measured 12 to 32 ms in the
running server), so the tail of every wait is slept on a worker thread
(`sleep_exact` in `app/scripts.py`). A wait now measures its value plus under
a millisecond.

### Script variables

Where a command takes a number, a script may have a **variable**: a bare name,
with no quotes.

```
[
  {"set_pressure": {"channel": 2, "pressure": P}},
  {"wait": T},
  {"zero_pressure": {"channel": 2}}
]
```

- A name is letters, digits and `_`, not starting with a digit. While one is
  typed, the editor offers the variables already in the script.
- A script with variables is a template. It is listed as *~ name* in italics,
  cannot be run from the Scripts tab, the console, a tracker action or another
  one-off, and is left out of their script lists.
- Array-wise automatic mode is what gives the variables their values, per
  cell. See [ONEOFFS.md](ONEOFFS.md#array-wise-hybrid).
- On disk a variable is the string `"$P"`, so script files stay valid JSON.
  The editor converts both ways.
- A variable can stand for any number, including a channel or a loop count,
  but not for a choice such as an axis.

## Mini console

The button in the lower right opens a compact console that stays over the
stream. It has its own feed, accepts the same commands, and can be dragged and
collapsed. Its position and open state persist.

Because it sits over the live feed, it does not dim or blur the background, and
the rest of the app stays clickable while it's open. Escape closes it.

## Opening animation

The panel warps out of the button rather than simply appearing.

It's built as a stack of thin horizontal slices. Each slice is rotated by its
own angle and the angles differ by distance from the button, so the panel shears
as it grows instead of tumbling as one rigid piece. A single `p` from 0 to 1
drives the whole thing: every slice derives its rotation and scale from it, so
one variable per frame produces the entire motion.

Opening and closing are the same code path with the direction of `p` reversed
through the same easing, which is why the close is exactly the opening played
backwards.

The console keeps rendering live during the animation, and the snapshot is
aligned to the live feed's scroll position so nothing shifts at the end.
