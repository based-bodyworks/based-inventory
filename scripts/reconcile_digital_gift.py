"""Preview by default. Apply only after approval of this exact saved correction."""

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from based_inventory.nonphysical_sales import reconcile_saved_window, reconcile_unsent
from based_inventory.velocity_archive import VelocityArchive


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--history", required=True)
    parser.add_argument("--expected-capture", required=True)
    parser.add_argument("--expected-package", required=True)
    parser.add_argument("--next-capture", help="Expected capture ID for the following date")
    parser.add_argument("--next-package", help="Expected package ID for the following date")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if bool(args.next_capture) != bool(args.next_package):
        parser.error("--next-capture and --next-package must be supplied together")
    if args.next_capture:
        expected = {
            args.day: (args.expected_capture, args.expected_package),
            args.day + timedelta(days=1): (args.next_capture, args.next_package),
        }
        with VelocityArchive(args.history, read_only=not args.apply) as storage:
            packages = reconcile_saved_window(storage, expected, apply=args.apply)
    else:
        with VelocityArchive(args.history) as storage:
            package = reconcile_unsent(
                storage, args.day, args.expected_capture, args.expected_package, apply=args.apply
            )
        packages = {args.day: package}
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for day, package in packages.items():
        (args.out_dir / f"daily-sales_{day}.md").write_text(package.summary + "\n")
        (args.out_dir / f"daily-sales_{day}.xlsx").write_bytes(package.report)
        print(
            json.dumps(
                {
                    "applied": args.apply,
                    "version": package.version_id,
                    "capture": package.capture_id,
                }
            )
        )


if __name__ == "__main__":
    main()
