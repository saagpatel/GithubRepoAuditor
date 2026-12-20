# P-04 last-touch census review handover

2026-12-20

- All census Git commands use `--no-replace-objects`. Installing a replacement
  ref changed zero census fields in the regression test.
- Branch and upstream ref reads remove one terminating newline and preserve
  trailing U+00A0. Both tracking-ref layouts reported `behind-remote` with the
  expected upstream date.
- `P04_PYTHON=python3.13 scripts/check.sh` passed 113 tests and both independent
  CLI oracle cases. Ruff lint and format checks and mypy reported zero issues.
- The review fixes are ready for dispatcher commits and independent review.
