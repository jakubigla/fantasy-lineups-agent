---
applyTo: "**"
description: Design rules for parsers, Claude calls and notifications
---

# Design rules

- **Parsers are pure.** HTML in, models out, no network. A layout change becomes an alert ("could
  not read …"), not a crash, and never a write.
- **Claude is optional.** Every Claude call has a rules fallback, a timeout and a daily cap. A
  failing or slow Claude must never leave a lineup unset.
- **Quiet by default.** Only alerts the user must act on (`login:`, `guard:`, `crash`,
  `battery`) and each roster change (`roster:`, a roto add/drop) raise a macOS notification.
  Everything else goes to `status` and the summary.
