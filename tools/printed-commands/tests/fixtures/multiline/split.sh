#!/bin/sh
uvx --from mcp-audits \
  mcp-audit \
  scan --ssrf-check
pip install \
  "mcp-audit"
