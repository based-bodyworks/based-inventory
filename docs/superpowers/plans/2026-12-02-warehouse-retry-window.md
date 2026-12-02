# Warehouse retry window implementation

1. Reproduce a late source-count change with a real order parser and a virtual clock. Show that two complete scans fail under the old shared limit. Cover stalled pages, the absolute bound, extraction cleanup and warehouse monitoring.
2. Increase the shared order-scan limit to 27,000 seconds and extraction limit to 28,800 seconds. Give warehouse monitoring 490 minutes by default, preserving other jobs and explicit overrides.
3. Set the proposed warehouse schedule to `5 7,8 * * *` with `--at-local-time 00:05`. Check summer, winter, transition dates and the rejected adjacent UTC candidate. Document the finite limits and deployment steps.
4. Run focused tests, the full suite and lint. Get a fresh read-only review of the exact final commit, resolve findings and open a PR to `main`. Leave it open for Avi's separate approval.
5. Keep the approved PR #40 recovery running independently. Do not deploy or change live settings while it is active.
