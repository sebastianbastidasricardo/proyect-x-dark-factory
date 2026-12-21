"""Uvicorn bootstrap: reads PORT/DATA_DIR, replays the journal and serves the app
that app.main.build_app returns."""

from __future__ import annotations

import os

import uvicorn

from app.journal import Journal
from app.main import build_app


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    data_dir = os.environ.get("DATA_DIR", "/data")
    os.makedirs(data_dir, exist_ok=True)
    journal = Journal(os.path.join(data_dir, "journal.jsonl"))
    app = build_app(journal)
    uvicorn.run(app, host="0.0.0.0", port=port, workers=1, loop="asyncio", log_level="info")


if __name__ == "__main__":
    main()
