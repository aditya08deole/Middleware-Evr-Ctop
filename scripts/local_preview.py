"""Run the development dashboard without starting the production scheduler."""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")
os.environ["PREVIEW_TELEMETRY_MONITOR"] = "true"

import utils  # noqa: E402


def _disable_preview_scheduler(app):
    return None


utils.init_scheduler = _disable_preview_scheduler

from app import app  # noqa: E402

app.run(
    host="127.0.0.1",
    port=int(os.environ.get("PORT", "8090")),
    debug=False,
    use_reloader=False,
)
