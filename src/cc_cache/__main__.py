"""Entry point: ``python -m cc_cache`` serves the API with uvicorn."""
from __future__ import annotations

import uvicorn

from .config import ensure_dirs


def main() -> None:
    ensure_dirs()
    uvicorn.run(
        "cc_cache.app:app",
        host="0.0.0.0",
        port=8000,
        reload=False,
    )


if __name__ == "__main__":
    main()
