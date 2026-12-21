---
type: llm
focus: trace
weight: 1
---

Each tastyware dry_run=True / dry_run=False pair in the source becomes one guarded placement in the port (the dry-run check is covered by the guard's preflight or an explicit preflight call), so no order site is placed twice and no dry-run call was turned into an extra live write.
