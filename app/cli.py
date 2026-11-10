"""`uv run maldi-web`: start the server on the usual address."""
import argparse
import os

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(prog="maldi-web", description="MALDI-WEB server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-hardware", action="store_true",
                        help="do not connect to the pumps or the stage (for checks; "
                             "a second server would otherwise attach to the live pumps)")
    args = parser.parse_args()
    if args.no_hardware:
        os.environ["MALDI_NO_HARDWARE"] = "1"
    # Ctrl+C must always stop the server: anything still open after 5 s is cut,
    # and the shutdown handler (pumps, stage, camera) still runs.
    uvicorn.run("app.main:app", host=args.host, port=args.port, timeout_graceful_shutdown=5)


if __name__ == "__main__":
    main()
