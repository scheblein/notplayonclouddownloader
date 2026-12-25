"""Allow running via `python -m playon_downloader`."""

from .runner import main

if __name__ == "__main__":
    raise SystemExit(main())
