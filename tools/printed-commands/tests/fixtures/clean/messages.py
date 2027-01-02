HELP = (
    "Review it with: uvx --from mcp-audits "
    "mcp-audit check --config ./mcp.json "
    "--output-json report.json"
)
INSTALL_LINES = [
    "pip install mcp-audits",
    "uvx --from mcp-audits mcp-audit check",
]
def fail(path):
    raise SystemExit(f"run: uvx --from mcp-audits mcp-audit check --output-json {path}")
