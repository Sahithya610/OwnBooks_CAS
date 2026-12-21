"""Run the configured daily CAS batch once, without waiting for its schedule."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.daily_cas_workflow import build_local_daily_scheduler


def main() -> int:
    result = build_local_daily_scheduler().run_now()
    summary = result["summary"]
    print(json.dumps({
        "summary": {key: value for key, value in summary.items() if key != "individual_results"},
        "individual_results": [
            {
                "index": item.get("index"),
                "filename": item.get("filename"),
                "status": item.get("status"),
                "job_id": (item.get("job") or {}).get("job_id"),
                "duplicate": item.get("duplicate", False),
                "error": item.get("error"),
            }
            for item in summary.get("individual_results", [])
        ],
    }, indent=2, allow_nan=False))
    return 0 if result["summary"]["failed_reports"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
