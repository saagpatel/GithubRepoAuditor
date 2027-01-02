# Clean tree

Review your config without connecting to anything:

```sh
uvx --from mcp-audits mcp-audit check --config ./mcp.json
```

Connect on purpose, with the extra checks:

```sh
uvx --from mcp-audits \
  mcp-audit check --connect-all --ssrf-check \
  --output-json "$REPORT"
```

Install it once: `uv tool install 'mcp-audits[labs]'` or `pip install "mcp-audits>=3,<4"`.

Pin the live version: `pipx install mcp-audits==3.0.0`.

The `mcp-audit` command is the same as `mcp-audits`. The file ~/.mcp-audit.yaml holds overrides.
mcp-audit is a command line tool, and so is uvx. Run `uvx fastmcp-builder` to start a project.

Node side: `npx -y -p saagar-mcp-kit@0.2.0 mcp-kit-smoke` and `npm install --save-dev saagar-mcp-kit@^0.2.0`.
