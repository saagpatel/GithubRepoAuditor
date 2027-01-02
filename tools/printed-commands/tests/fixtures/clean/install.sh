#!/bin/sh
set -e
# Static review first. It connects to nothing.
uvx --from mcp-audits mcp-audit check --config "$CFG" \
  --inject-check --ssrf-check \
  --output-json "$REPORT" --verbose
if mcp-audit check --config "$CFG" --connect-all --inject-check > /dev/null 2>&1; then
  echo ok
fi
