# Printed commands

Every install line and `mcp-audit` command that a repo prints should work today. This folder holds the table of what is published and a checker that tests printed commands against it.

Standard library only, Python 3.12 or newer. The checker reads files. It never runs a command it finds, never connects to anything and never touches the network.

## Files

| File | What it is |
| --- | --- |
| `packages.json` | Every published package: name, store, owner, source link, license, live version, code version, release tag, last checked. Also the published versions, the commands and extras each package provides, and known wrong spellings. |
| `packages.html` | The same table as one static page, made by `render_packages.py`. |
| `refresh_packages.py` | Rewrites the live fields of `packages.json` from the public PyPI and npm JSON APIs, the command names inside the published wheel, `git ls-remote` and the manifest of each repo whose row names one. Read-only. A partial answer leaves the row as it was. |
| `download.py`, `answers.py`, `pypi.py`, `wheels.py`, `licenses.py`, `npm.py` | What the refresher uses to fetch and check the answers of the stores. |
| `mcp_audit_cli.json` | The published `mcp-audit` command line: commands, options, values, choices. |
| `gen_cli_spec.py` | Rebuilds `mcp_audit_cli.json` by running `--help` and `--help-all` (and nothing else) on the published package in a clean temp folder. |
| `check_printed_commands.py` | The command line of the checker. |
| `scan.py`, `units.py`, `objects.py`, `plain.py`, `python_source.py`, `lists.py`, `commands.py`, `words.py`, `walk.py` | Reading: which files, which lines, which words make a command. |
| `package_rules.py`, `cli_rules.py`, `versions.py`, `table.py` | Rules: names, extras, versions, command names, `mcp-audit` arguments. |
| `allowlist.py`, `allowlist.json` | What the checker reports but does not fail on. One reason per entry. |
| `compact_json.py` | Writes the two generated JSON files short, one field per line. |
| `tests/` | Fixtures and tests. |

## Run the checker

```sh
python3 tools/printed-commands/check_printed_commands.py ~/Projects/some-repo [~/Projects/other-repo ...]
```

Output names the file and line of each failure, then the command text. Exit status is 0 when clean, 1 when any failure is outside the allowlist, 2 when the table, spec or allowlist cannot be read, or when a file or folder in a root cannot (each is named). Binary files, lock files, links and folders of built or installed files (`build`, `dist`, `target`, `env`, `coverage`, `node_modules` and the like, see `walk.py`) are skipped. A file over 20 MB is not read and counts as one that cannot be.

Useful flags: `--list` (print every command found), `--json` (machine output with per-repo counts), `--no-allowlist`, `--show-allowed`, `--strict-allowlist` (fail on an entry that matched nothing), `--exclude-dir NAME`.

Paths are reported and matched as `REPO/path`, where `REPO` is the folder name of the scanned root. To check a clean copy of a branch without touching a checkout, export it with `git archive REF | tar -x -C SOME/NEW/REPO-NAME` and scan that.

## What it finds

Install and run lines: `uvx`, `uv tool install` and `uv tool run`, `uv pip install`, `pip install`, `pipx`, `npx`, `npm install`, `pnpm`, `yarn`, `bunx`. Plus `mcp-audit` and `mcp-audits` commands.

Where: Markdown, HTML (tags and entities removed, including text flattened from HTML), JSON strings, `command` plus `args` arrays in JSON, TOML, YAML and fenced blocks, shell, VHS `.tape` files, and string literals in source code. A command split with a trailing backslash, or across adjacent string literals, is joined first and reported on its first line.

Checks:

- Package name against the table: wrong spelling, a name from the other store, a deprecated package, a near miss of a name we own, any new `saagar-` name.
- Version: never published, an older version than the live one, or a range that excludes the live version. A pin to an older version also skips the 3.x command check, because the older command line may be right for it.
- Extras and command names the package does not provide.
- `mcp-audit` arguments against `mcp_audit_cli.json`: unknown commands and options, a flag given a value (`--json PATH`), bad choices, the removed commands, and the 2.x scan form. Each refused scan form is reported with the reason and the safe replacement, which connects to nothing. The form that starts every server on the machine (`check --include-discovered --connect-all`) is reported unless a warning sits within six lines of it.

Install and run lines are read everywhere, also inside a sentence; the words of the sentence that follow are not taken for packages or arguments. A mention of `mcp-audit` in a sentence is left alone. It counts as a command when it is in backticks or `<code>`, follows a prompt or a pipe, starts a line in a code block or shell file, or begins with a known command word.

## Keep it current

```sh
python3 tools/printed-commands/refresh_packages.py          # live versions, tags, check dates
python3 tools/printed-commands/gen_cli_spec.py              # after a new mcp-audits release
python3 tools/printed-commands/render_packages.py           # the HTML page
python3 -m unittest discover -s tools/printed-commands/tests   # some 15 seconds, no network
```

To add a package, add a row with `name`, `store`, `repo`, `manifest` and `found_by` (`listed` or `search`), then run the refresher. Rows found by search carry a note saying so. A row whose `manifest` is null uses the store only: its source repo is never asked, and its tag reads "not checked".

The checker warns when the CLI spec is for an older `mcp-audits` than the table says is live.

## Allowlist

An entry has a `path` glob (matched against `REPO/path`, `*` crosses slashes), a `reason`, and optional narrowing fields:

- `codes` and `starts`: only these rule codes, only commands that begin with exactly these words. More words may follow; a longer last word is another command. An unknown or empty field is an error.
- `command`: the one printed command the entry covers (a string or a list). The entry must name one exact path and give `codes`. One more word is another command. Restoring a normal old command in the same file still fails. Used for the recorded sample receipts and for tests that name the old command to forbid it.
- `pending_release`: `{"package": "mcp-audits", "version": "3.1.0"}`. For a command that is on a main branch but not in a published release. The entry covers the line only while the table shows an older version live. When `packages.json` shows that version live and the command is still unknown to `mcp_audit_cli.json`, the line fails again by itself, with a note. After a release, run `refresh_packages.py` and `gen_cli_spec.py`; the entry then matches nothing and can go.

Entries that name a private repository go in `allowlist.private.json` beside it. Git ignores that file, and the checker reads both by default.

Use the allowlist for dated history, recorded samples and frozen files. A command people can copy today gets fixed, not listed. An entry for a frozen repo is removed when the freeze ends. `--strict-allowlist` fails on entries that matched nothing.

## Limits

- It reads text. A command assembled at run time from pieces is not seen.
- `mcp-audit` arguments are checked only for the published package. After `uvx --from git+https://...` or `uvx --from .` they are not, because that code can differ.
- A package name close to one of ours is reported as a likely misspelling, even if someone else owns it. Add an allowlist entry for a real one.
- Packages that `uv run --with` adds are not checked; the command it runs is.
- After an install command in the middle of a sentence, only the first package is surely read: in "Run pip install a b", `b` may be a word of the sentence.
- A tool name and its arguments in two places of a call, such as `spawn("uvx", ["NAME"])` or a tuple, are not put together. A list such as `["uvx", "NAME"]` is read.
- Files that may hold secrets, such as `.env`, keys and credential files, are never opened. They are known by their name alone.
- `.gitignore` is not consulted, so files that Git ignores are read too. Images are not read, SVG included.
- A code block in a page follows the rules of a shell. Comments between continued lines of a Dockerfile, its `ENTRYPOINT` with `CMD`, and folded YAML texts are only understood in files of their own.
- In source code other than Python, and in a page outside of a block that names its language, `{command: ..., args: [...]}` is only read when the whole object is plain: no `...base`, call, condition or sum anywhere in it.
- A hook that gives `entry: mcp-audit` and its `args:` on separate lines, as in `.pre-commit-hooks.yaml`, is not read as one command.
- HTML attributes are not read, so a command in `<Code code="...">` or `data-copy` is not seen.
- A YAML value that wraps onto the next line without `|` or `>` is read line by line, and a list with an unpaired quote in a plain word (`[a, don't]`) is not read.
- In JSON, a plain string that starts with `mcp-audit` and an unknown word is taken for a sentence. A `command` and `args` pair is always a command.
- Prose that happens to start a line with `mcp-audit` can look like a command. Fenced code and shell files are read as commands; other lines need a known command word.
- An option or a command at the end of a line without the value or argument it needs is not reported, because the value may be written in a form that is not read.
- The package table lists what was found. A store account export would add names this search missed.
