# P-04 last-touch census review fixes

| Target | Verification |
| --- | --- |
| Zero changes to census fields after installing a replacement ref | Compare the full result before and after replacing the head commit with a housekeeping commit. |
| One exact upstream match when the branch and upstream ref end in U+00A0 | Check that the census reports `behind-remote` and the expected upstream date. |
| Two passing CLI oracle cases | Compare the TSV fields with the known outcomes of a synthetic history before and after installing a replacement ref. |
| Zero failures in the census and activity tests, lint, and type check | Run the focused `scripts/check.sh` gate with one test worker and local fixtures. |
