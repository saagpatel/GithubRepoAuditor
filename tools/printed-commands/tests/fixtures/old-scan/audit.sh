#!/bin/sh
if mcp-audit scan --config "$CFG" --config-only \
  --skip-connect --override-config "$OVERRIDES" 2>/dev/null; then
  echo ok
fi
