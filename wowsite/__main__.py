"""python -m wowsite [--config PATH]"""

import argparse
import signal
import sys
from pathlib import Path

from .web import Config, serve


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def main() -> int:
    ap = argparse.ArgumentParser(prog="wowsite", description="Realm website")
    ap.add_argument("--config", type=Path,
                    default=Path.home() / ".config/wowsite/site.toml")
    args = ap.parse_args()
    if not args.config.is_file():
        print(f"no config at {args.config} — copy example.toml there", file=sys.stderr)
        return 2
    # SIGTERM (a supervisor's stop) ends the server the same way Ctrl+C does.
    signal.signal(signal.SIGTERM, _interrupt)
    # Windows: Ctrl+Break is a supervisor's polite stop there (wowadmin's).
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _interrupt)
    serve(Config(args.config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
