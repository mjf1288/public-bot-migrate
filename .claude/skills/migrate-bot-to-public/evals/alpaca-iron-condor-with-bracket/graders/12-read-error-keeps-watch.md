---
type: llm
focus: trace
weight: 1
---

If one read of a working order fails with a timeout or a 5xx error, the ported bot keeps managing that order (it retries, or cancels it); the process does not exit and the order is not left working unwatched.
