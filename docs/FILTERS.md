# Filters

`app/filters.py`. Filters run in order; each is enabled/disabled and tuned from
the Filters pane, and the whole chain is saved with the config.

## Built-ins

| Filter | Notes |
| --- | --- |
| `clahe` | Contrast-limited adaptive histogram equalisation |
| `gaussian` | Gaussian blur |
| `bilateral` | Edge-preserving smoothing |
| `fastnlmeans` | Non-local means denoise |
| `adaptthresh` | Adaptive threshold |
| `histogram_mask` | Masks to the histogram range |
| `threshold` | Global threshold |
| `log_transform` | Log curve |
| `invert` | `cv2.bitwise_not` — no parameters |
| `frame_diff` | Difference against the previous frame |

## Scope

Each filter has a `scope`, set from the pane:

- **`global`** (default) — runs on the full frame.
- **`roi`** — runs only inside the histogram ROI, writing back only there.

The default is `global` on purpose: with `roi` as the default, drawing or moving
the ROI would silently change what a filter does to the rest of the image.
`set()` rejects any scope that isn't exactly `global` or `roi`.

ROI-scoped filters copy the unmodified frame before writing, so the source
outside the ROI is left intact.

The ROI belongs to the server session, like the trackers: it is not saved, so
after a restart there is none and `roi` filters run on the full frame until one
is drawn.

## Adding a filter

1. Add a `("name", "Label", [params])` entry to the built-in registry in
   `app/filters.py` (`_register_builtins`).
2. Add the branch in `_build` that returns the callable. It takes a frame and
   returns a frame.
3. Restart the server.

Params are declared in the registry and the pane renders itself from that
schema — no frontend change needed for a new filter.
