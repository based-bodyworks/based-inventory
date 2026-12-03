"""Preview by default. Apply only after approval of this exact saved correction."""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from based_inventory.nonphysical_sales import reconcile_unsent
from based_inventory.velocity_archive import VelocityArchive


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--history", required=True)
    parser.add_argument("--expected-capture", required=True)
    parser.add_argument("--expected-package", required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    with VelocityArchive(args.history) as storage:
        package = reconcile_unsent(
            storage, args.day, args.expected_capture, args.expected_package, apply=args.apply
        )
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / f"daily-sales_{args.day}.md").write_text(package.summary + "\n")
    (args.out_dir / f"daily-sales_{args.day}.xlsx").write_bytes(package.report)
    print(
        json.dumps(
            {"applied": args.apply, "version": package.version_id, "capture": package.capture_id}
        )
    )


if __name__ == "__main__":
    main()
