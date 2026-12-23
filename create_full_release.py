"""Publish a signed full release using the next minor version or an explicit --version."""
from scripts.release_common import main


if __name__ == "__main__":
    raise SystemExit(main("full"))
