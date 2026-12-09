"""Third-party providers, kept behind small interfaces ("ports and adapters").

Analogy: a wall socket (the port) and plugs (adapters). The rest of PaySplit
only knows the socket's shape: "start a KYC check", "send a transfer". Each
provider (Didit, Paystack, ...) is a plug that fits that socket. Swapping a
provider means writing a new plug, not rewiring the house.

Rules (Project Scope, Appendix B):
- The split engine, ledger and scheduler import only `types`, `verification`,
  `payments` and `router` from this package, never a specific adapter module.
  tests/test_architecture.py fails the build if that rule is broken.
- Every provider response is converted to the normalized types in `types.py`,
  so the core never sees provider-specific statuses.
"""
