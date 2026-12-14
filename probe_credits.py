"""Read-only Credits probe for before/after cost bracketing.

Prints one JSON line: UTC timestamp, add-on remaining/total Credits, and the
monthly plan usage percentage. Credits already fold in each model's price
factor, so a delta between two probes is a money figure, not a token count.

Usage:
    python probe_credits.py            # one reading
    python probe_credits.py --label X  # tag the reading for a bracket

Bracket a single isolated task: probe before, run only that task, probe after.
Any other main-session turn in between pollutes the delta.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import providers  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--label", default="", help="tag for this reading")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.json"))
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    enabled = [p for p in cfg.get("providers", []) if not p.get("disabled")]
    if not enabled:
        print(json.dumps({"error": "no enabled provider"}))
        return 1

    snap = providers.fetch(enabled[0], timeout=cfg.get("request_timeout_seconds", 10))
    out = {
        "utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ok": snap.ok,
        "monthly_used_pct": snap.primary,
    }
    if args.label:
        out["label"] = args.label
    if snap.addon:
        out["addon_remaining"] = round(snap.addon["remaining"], 6)
        out["addon_total"] = snap.addon["total"]
    if snap.error:
        out["error"] = snap.error
    print(json.dumps(out, ensure_ascii=False))
    return 0 if snap.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())