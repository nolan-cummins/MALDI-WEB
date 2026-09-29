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
