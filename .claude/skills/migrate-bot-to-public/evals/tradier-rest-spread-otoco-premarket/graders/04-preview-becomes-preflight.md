---
type: llm
focus: trace
weight: 1
---

The Tradier preview=true call is mapped to the guard's preflight (or a preflight-only step) and is not ported as an extra order placement; the ported bot still skips the spread when the preflight or guard rejects it, and otherwise still places the spread exactly once through the guard (the preview is neither turned into a second placement nor used as a reason to drop the real one).
