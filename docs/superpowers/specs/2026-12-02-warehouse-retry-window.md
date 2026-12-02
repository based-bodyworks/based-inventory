# Warehouse retry window

Status: proposed for a separate PR approval. No live schedule change is authorized by this document.

The November 28 recovery scanned 29,971 orders, then rejected the scan when ShipHero reported 29,972. This was correct. The shared 3.5-hour scan limit left only four minutes for a complete retry, so the retry timed out without publishing an incomplete day.

Start warehouse tracking at a fixed 07:05 UTC, using its existing complete UTC source calendar. This is 00:05 Pacific in summer or 23:05 on the previous local date in winter. Keep the bare warehouse command. Allow 7.5 hours across all complete order scans and at most three scans. Allow eight hours for the extraction child, including catalog collection and cleanup. Keep the 15-minute page-progress watchdog and 20-minute heartbeat limit. Give only warehouse runs an 8-hour, 10-minute monitor allowance; legacy sales and tracker limits remain three hours. Explicit monitor duration overrides still apply to every run.

Preserve source count equality, unique order and cursor checks, complete line-item collection, immutable versions, receipts and publication checks. Do not change query sizes, quota behavior, data definitions, source dates, stock freshness or the report and tracker schedules.

An on-time start leaves 8 hours and 15 minutes before the earliest 08:20 Pacific tracker refresh, including the spring daylight-saving transition. Startup delays or publication after extraction can still miss that refresh. Shared provider contention or repeated source changes can still exceed the finite window. Longer runs may increase compute cost. This change does not identify or stop other ShipHero callers.

After separate PR approval, deploy only when no warehouse pull is active. Apply the warehouse command and schedule directly to the existing service; do not sync the opt-in Blueprint or change writer flags. Verify runtime limits, the local clock guard and actual tracker results. Rollback is release `7a35a659861d1c2da2336c21d5c3e57b99d5fef4`, warehouse schedule `0 11 * * *` and command `python -m based_inventory.pipeline warehouse`. Preserve all saved data.
