"""Allow ``python -m memex`` to behave like the ``memex`` CLI."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    raise SystemExit(main())