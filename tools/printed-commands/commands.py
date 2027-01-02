"""Turn the words after a launcher (uvx, pip, npx, mcp-audit ...) into a command with package specs."""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Set, Tuple

from units import COMMAND_KEY, Unit, fenced, tick_runs
from words import is_placeholder, open_quote, shellish, strip_trailing_punct, tokenize

def _flags(values: str) -> str:
    """Flags between a tool and its verb: pip -q install, npm --prefix web install. Only `values` take one there."""
    return rf"(?:\s+(?:(?:{values})\s+[^\s-]\S*|(?!(?:{values})\s+[^\s-])--?[A-Za-z][\w-]*(?:=\S+)?))"


_UV_FLAG = _flags("--python-preference|--python-fetch|--preview-features?|--directory|--project|--python|--cache-dir|--config-file|--color|--allow-insecure-host")
_PIP_FLAG = _flags("--python|--log|--proxy|--cache-dir|--trusted-host|--cert|--client-cert|--timeout|--default-timeout|--retries|--exists-action|--use-feature|--use-deprecated|--keyring-provider|--resume-retries")
_NPM_FLAG = _flags("--prefix|-C|--cache|--userconfig|--workspace|-w|--registry|--loglevel")
_PNPM_FLAG = _flags("--filter|-F|--dir|-C|--registry|--loglevel|--package")
_YARN_FLAG = _flags("--cwd|--registry")
_MAX = "{0,8}"
_EXE = r"(?:\.(?:exe|cmd))?"  # on Windows
LAUNCHER_RE = re.compile(
    rf"""(?<![\w./~@:-])(?:(?<![${{}}])[\w.~$/\\{{}}-]*[/\\])?(?<![\w.~@:-])
    (?P<l>
        uvx{_EXE}
      | uv{_EXE}{_UV_FLAG}{_MAX}\s+tool{_UV_FLAG}{_MAX}\s+(?:install|run|upgrade)
      | uv{_EXE}{_UV_FLAG}{_MAX}\s+pip{_UV_FLAG}{_MAX}\s+install
      | uv{_EXE}{_UV_FLAG}{_MAX}\s+add
      | (?:python[\d.]*{_EXE}\s+-m\s+)?pip[\d.]*?{_EXE}{_PIP_FLAG}{_MAX}\s+install
      | (?:python[\d.]*{_EXE}\s+-m\s+)?pipx{_EXE}{_PIP_FLAG}{_MAX}\s+(?:install|run|upgrade|inject)
      | npx{_EXE}
      | npm{_EXE}{_NPM_FLAG}{_MAX}\s+(?:install|in|i|add|exec|x)
      | pnpm{_EXE}{_PNPM_FLAG}{_MAX}\s+(?:add|dlx|install|i)
      | pnpx{_EXE}
      | yarn{_EXE}{_YARN_FLAG}{_MAX}\s+(?:global\s+|workspace\s+[\w@./-]+\s+)?(?:add|dlx)
      | bunx{_EXE}
      | bun{_EXE}{_YARN_FLAG}{_MAX}\s+(?:add|x|install|i)
      | mcp-audits?{_EXE}
    )(?![\w./@:=<>\[{{(~!+\\-])
    | (?<=[A-Za-z]\.)(?P<glued>mcp-audits?)(?=\s+(?:scan|check|monitor)\b)   # "report.mcp-audit scan": text flattened from HTML
    """,
    re.VERBOSE,
)


# The same without mcp-audit, which is also the command that other launchers run.
_INSTALLER_RE = re.compile(re.sub(r"\n\s+\| mcp-audits\?\S*\n", "\n", LAUNCHER_RE.pattern.split("\n    | (?<=[A-Za-z]")[0]), re.VERBOSE)


_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])(?:\s+|$)")

NPM_RUNNERS = {"npx", "bunx", "pnpm dlx", "yarn dlx", "npm exec"}
NPM_LAUNCHERS = NPM_RUNNERS | {"npm install", "pnpm add", "pnpm install", "yarn add", "bun add"}
PYPI_RUNNERS = {"uvx", "uv tool run", "pipx run"}


def _words(text: str) -> Set[str]:
    return set(text.split())


# Options that take a separate value, so the value is not mistaken for a package name. The same letter
# differs between tools (`-w` is --with for uvx, a flag for pnpm), so each tool has its own set.
_UV = _words("""
    --with -w --with-editable --with-requirements --with-executables-from -p --python --python-platform --python-version
    -i --index --index-url --default-index --extra-index-url -f --find-links --index-strategy --keyring-provider
    --resolution --prerelease --fork-strategy -C --config-setting --config-settings-package --link-mode --exclude-newer
    --exclude-newer-package --refresh-package --upgrade-package -P --reinstall-package --no-build-package
    --no-binary-package --no-build-isolation-package --no-sources-package --env-file --cache-dir --color --directory
    --project --config-file --allow-insecure-host --python-preference --python-fetch --preview-feature --preview-features -c --constraint --constraints -b --build-constraint
    --build-constraints --override --overrides --excludes --torch-backend --from --prerelease-package --upgrade-group
""")
_NPM = _words("""
    -C --location --save-prefix --script-shell --node-options --globalconfig --cafile --proxy --https-proxy --noproxy --fetch-timeout --fetch-retries --audit-level --depth --registry --prefix --cache --userconfig --loglevel --tag --otp --scope --access -w --workspace --before --min-release-age
    --min-release-age-exclude --cpu --os --libc --allow-scripts --allow-directory --allow-file --allow-git --allow-remote
""")
VALUE_OPTS: Dict[str, Set[str]] = {
    "uv": _UV,
    "uv pip": _UV | _words("-r --requirement --requirements -e --editable --extra --group -t --target --prefix --only-binary --no-binary --cert --output-format --no-editable-package"),
    "uv add": (_UV - {"-w"}) | _words("-r --requirements -m --marker --extra --group --optional --rev --tag --branch --package --script --bounds --no-install-package"),
    "pip": _words("""
        -r --requirement -c --constraint --build-constraint -e --editable -i --index-url --extra-index-url -f --find-links
        -t --target --prefix --root --src --platform --python-version --implementation --abi --only-binary --no-binary
        --progress-bar --upgrade-strategy -C --config-settings --global-option --cache-dir --proxy --retries --timeout --default-timeout
        --trusted-host --cert --client-cert --python --log --report --use-feature --use-deprecated --exists-action --group
        --keyring-provider --root-user-action --requirements-from-script --all-releases --only-final --uploaded-prior-to
        --resume-retries --refresh-package
    """),
    "pipx": _words("--spec --python --pip-args -i --index-url --suffix --preinstall --with -r --requirement --backend --fetch-python --python-args --cooldown --app --lock --output --upgrade-strategy --include-resources-from"),
    "npm": _NPM | _words("--omit --include --install-strategy"),
    "npx": _NPM | _words("-p --package -c --call"),
    "pnpm": _words("--save-prefix --save-catalog-name --lockfile-dir --state-dir --npmrc-auth-file --workspace-packages --https-proxy --http-proxy --no-proxy --filter-prod --workspace-concurrency -C --dir -F --filter --registry --store-dir --reporter --loglevel --package --allow-build --cpu --os --libc --env-file"),
    "yarn": _words("-p --package --cwd --registry --modules-folder --cache-folder"),
    "bun": _words("-F --filter -c --config --cpu --os --libc --linker --catalog --concurrent-scripts --network-concurrency --minimum-release-age-excludes --registry --cwd --env-file --ca --cafile --minimum-release-age --backend --cache-dir --omit"),
    "bunx": _words("-p --package --registry --cwd --env-file --ca --cafile --minimum-release-age"),
}


def _value_opts(launcher: str) -> Set[str]:
    for key in ("uv pip", "uv add"):
        if launcher.startswith(key):
            return VALUE_OPTS[key]
    if launcher == "npm exec":
        return VALUE_OPTS["npx"]
    return VALUE_OPTS["uv" if launcher == "uvx" else launcher.split()[0]]


# Words that start a sentence after a command: "pip install foo to get bar".
_PROSE = _words("""
    a an and are as at because before but by can do for from gives has have here if in into is it its of on once or so that the
    then there this to until was when where which while will with works you your
""")


@dataclass
class Spec:
    """One package argument of an install or run line."""

    name: str
    extras: List[str]
    version_spec: str  # "" when unpinned; PEP 440 text or npm range text


@dataclass
class Command:
    launcher: str
    line: int
    text: str  # original text of the command, for reporting
    specs: List[Spec] = field(default_factory=list)
    run_command: Optional[str] = None  # command run by uvx/npx, if known
    run_args: List[str] = field(default_factory=list)
    from_given: bool = False
    level: int = 2  # 2 certainly a command, 1 starts a line, 0 inside a sentence
    store: str = "pypi"
    cli_tokens: Optional[List[str]] = None  # tokens after a bare `mcp-audit`
    start: int = 0  # where the launcher starts in its text
    unread_source: bool = False  # --from names a folder, a Git URL or a variable: nothing published to check against


def _pypi_spec(raw: str) -> Optional[Spec]:
    raw = raw.strip().strip("'\"")
    if not raw or raw[0] in ".~/-" or "://" in raw or raw.startswith(("git+", "file:")):
        return None
    if re.search(r"\.(whl|zip|tar\.gz|tgz|txt|toml|cfg)$", raw):
        return None
    if is_placeholder(re.split(r"[=<>!~\[@\s]", raw.lstrip("<"), maxsplit=1)[0]) or raw[0] == "<":
        return None
    raw = raw.split(";")[0].strip()
    m = re.match(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[(?P<extras>[^\]]*)\])?\s*(?P<spec>.*)$", raw)
    if not m:
        return None
    name, extras, spec = m.group("name"), m.group("extras") or "", m.group("spec").strip()
    if spec.startswith("@"):
        rest = spec[1:].strip()
        if re.search(r"[:/]", rest) and rest[0] != "$":
            return None
        spec = "" if rest in ("latest", "") else f"=={rest}"
    if re.search(r"[${]|<[A-Za-z]", spec):
        spec = ""  # the version is filled in later; the name can still be checked
    if spec and not re.match(r"^(?:===|==|!=|<=|>=|~=|<|>)", spec):
        return None
    return Spec(name, [e.strip() for e in extras.split(",") if e.strip()], spec.replace(" ", ""))


def _npm_spec(raw: str) -> Optional[Spec]:
    raw = raw.strip().strip("'\"")
    if not raw or raw[0] in ".~/-" or "://" in raw or raw.startswith(("git+", "file:", "github:")):
        return None
    name, at, version = raw.rpartition("@") if "@" in raw[1:] else (raw, "", "")
    if "@npm:" in raw:
        return _npm_spec(raw.split("@npm:", 1)[1])  # an alias: npm install NEW@npm:REAL@1
    if is_placeholder(name):
        return None
    if at and is_placeholder(version):
        raw = name  # the version is filled in later; the name can still be checked
    m = re.match(r"^(?P<name>(?:@[A-Za-z0-9._~-]+/)?[A-Za-z0-9][A-Za-z0-9._~-]*)(?:@(?P<spec>.+))?$", raw)
    if not m:
        return None
    return Spec(m.group("name"), [], (m.group("spec") or "").strip())


def _split_options(tokens: List[str], value_opts: Set[str], runner: bool) -> Tuple[Dict[str, List[str]], List[str]]:
    """Return ({option: [values]}, positionals). After the first positional, a runner's words belong to
    the command it runs; an install line may still hold options."""
    opts: Dict[str, List[str]] = {}
    pos: List[str] = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t == "--" and not (runner and pos):  # after the command it belongs to the command
            pos.extend(tokens[i + 1 :])
            break
        if t.startswith("-") and len(t) > 1 and not (runner and pos):
            if "=" in t and t.startswith("--"):
                k, v = t.split("=", 1)
                opts.setdefault(k, []).append(v)
            elif t in value_opts and i + 1 < len(tokens):
                opts.setdefault(t, []).append(tokens[i + 1])
                i += 1
            elif t[:2] in value_opts:  # -pNAME and -p=NAME
                opts.setdefault(t[:2], []).append(t[2:].removeprefix("="))
            elif re.fullmatch(r"-[A-Za-z]{2,}", t) and "-" + t[-1] in value_opts and i + 1 < len(tokens):  # -yp NAME
                opts.setdefault("-" + t[-1], []).append(tokens[i + 1])
                i += 1
            else:
                opts.setdefault(t, [])
            i += 1
            continue
        pos.append(t)
        i += 1
    return opts, pos


def _pre_verb_flag(launcher: str) -> str:
    launcher = re.sub(r"\.(?:exe|cmd)(?=\s|$)", "", launcher.strip())
    tool = re.sub(r"^python[\d.]*\s+-m\s+", "", launcher).split()[0]
    return {"uv": _UV_FLAG, "npm": _NPM_FLAG, "pnpm": _PNPM_FLAG, "yarn": _YARN_FLAG, "bun": _YARN_FLAG}.get(tool, _PIP_FLAG)


def canonical_launcher(text: str) -> str:
    """`python3 -m pip -q install` and `pip3.12 install` are both "pip install"."""
    text = re.sub(r"\.(?:exe|cmd)(?=\s|$)", "", text)
    words = re.sub(_pre_verb_flag(text), "", re.sub(r"^python[\d.]*\s+-m\s+", "", text.strip())).split()
    words[0] = re.sub(r"^pip[\d.]+$", "pip", words[0])
    if words[:2] == ["yarn", "workspace"]:
        del words[1:3]
    words = [w for w in words if w != "global"]
    if words[0] == "pnpx" or words == ["bun", "x"]:
        return "pnpm dlx" if words[0] == "pnpx" else "bunx"
    if words in (["npm", "x"], ["npm", "in"]):
        words[1] = "exec" if words[1] == "x" else "install"
    if words[0] == "bun":
        words[1] = "add"
    if words[0] in ("npm", "pnpm") and words[1] in ("i", "add") and words != ["pnpm", "add"]:
        words[1] = "install"
    return " ".join(words)


def _listed(values: List[str]) -> List[str]:
    """`--with a,b` names two packages. A comma inside [extras] or a version range does not split."""
    return [part for v in values for part in re.split(r",(?=\s*[A-Za-z])(?![^\[]*\])", v)]


def build_command(launcher_text: str, tokens: List[str], line: int, text: str, level: int, exact: bool = False, inside: bool = False) -> Optional[Command]:
    """`inside`: a word of a sentence stands before the command, so a plain word after its first package is one as well."""
    launcher = canonical_launcher(launcher_text)
    # flags before the verb count too: pnpm --package=NAME dlx COMMAND
    tokens = [w for flag in re.findall(_pre_verb_flag(launcher_text), launcher_text) for w in flag.split()] + tokens
    if not exact:
        tokens = [word for t in tokens if (word := strip_trailing_punct(t)) or not t]  # '' is a word of its own
    cmd = Command(launcher=launcher, line=line, text=text, level=level)
    if launcher.startswith("mcp-audit"):
        if not tokens:
            return None  # a bare mention, nothing to check
        cmd.cli_tokens = tokens
        return cmd
    runner = launcher in NPM_RUNNERS or launcher in PYPI_RUNNERS
    opts, pos = _split_options(tokens, _value_opts(launcher), runner)
    if not runner and level < 2:
        end = next((i for i, word in enumerate(pos) if word.lower() in _PROSE or (i and inside and word.isalpha())), len(pos))
        pos = pos[:end]  # the sentence goes on after the packages
    if launcher == "pipx inject":
        pos = pos[1:]  # the first one names an environment, which may have a name of its own
    if launcher in NPM_LAUNCHERS:
        cmd.store = "npm"
        read = _npm_spec
        given = opts.get("-p", []) + opts.get("--package", []) if runner else []
    else:
        read = _pypi_spec
        given = opts.get("--spec" if launcher == "pipx run" else "--from", [])
    if runner:
        cmd.from_given = bool(given)
        if level < 2 and not given and pos and pos[0].lower() in _PROSE:
            return None  # "uvx and npx are runners"
        main = [read(v) for v in (given or pos[:1])]
        cmd.specs.extend(sp for sp in main if sp)
        cmd.unread_source = None in main
        if given:
            cmd.run_command = pos[0] if pos else None
        elif main and main[0]:
            cmd.run_command = main[0].name
        cmd.run_command = cmd.run_command and re.sub(r"(?<=\w)\.exe$", "", cmd.run_command, flags=re.I)
        cmd.run_args = pos[1:]
    else:
        cmd.specs.extend(sp for sp in map(read, given) if sp)  # uv tool install --from PACKAGE NAME
        names = {sp.name.lower() for sp in cmd.specs}
        cmd.specs.extend(sp for sp in map(read, pos) if sp and sp.name.lower() not in names)
    if cmd.store == "pypi":
        extra = opts.get("--with", []) + (opts.get("-w", []) if launcher.startswith("uv") else [])
        cmd.specs.extend(sp for sp in map(_pypi_spec, _listed(extra)) if sp)
    return cmd if (cmd.specs or cmd.run_command) else None


_ENV_PREFIX = re.compile(r"^\s*(?:\$\s+)?(?:env\s+)?(?:[A-Za-z_]\w*=(?:\"[^\"]*\"|'[^']*'|[^\s\"']*)\s+)+$")
_SHELL_PREFIX = re.compile(r"^\s*(?:(?:if|elif|while|until|then|else|do|!|time|env|nohup|command|[A-Za-z_]\w*=[^\s\"']*)\s+)+$")


# `uv run mcp-audit ...`: the wrapper changes nothing about how sure the command is.
_RUN_VALUE = r"(?:--extra|--group|--with|--with-editable|--with-requirements|--python|-p|--directory|--project|--env-file|--package|--index|-m)"
_WRAPPER = re.compile(
    rf"\b(?:uv|poetry|pdm|hatch)\s+run(?:\s+(?:{_RUN_VALUE}\s+[^\s-]\S*|(?!{_RUN_VALUE}\s+[^\s-])--?[A-Za-z][\w-]*(?:=\S+)?)){{0,12}}\s+(?:--\s+)?$"
)
_IS_A_VALUE = re.compile(rf"\b(?:uv|poetry|pdm|hatch)\s+run\s(?:[^\n;&|]*\s)?{_RUN_VALUE}[ \t=]+\S*$")  # uv run --with mcp-audits


def context_level(prefix: str, floor: int = 1, ticks: Optional[int] = None) -> int:
    """How sure it is that a command starts after this prefix. 2: certain (in backticks, after a prompt, an
    operator or a key such as `run:`, or at the start of a shell line). 1: it starts a line, a table cell or
    what follows a colon, so the words after it may be prose. 0: the middle of a sentence. `ticks` is the
    number of backticks before the command, when the prefix holds only the end of a long line."""
    prefix = _WRAPPER.sub("", prefix)
    if floor == 2 and (note := _NOTE.match(prefix)):  # a comment in a shell file reads like text
        prefix, floor = prefix[note.end() :], 1
    if _ENV_PREFIX.match(prefix) or (floor == 2 and _SHELL_PREFIX.match(prefix)):
        return 2
    prefix = _ASSIGNED.sub("", prefix)
    if floor == 2:
        prefix = _STARTER.sub("", prefix)
    p = prefix.strip()
    table = floor < 2 and p.startswith("|")
    p = re.sub(r"^\|\s*", "", p)
    p = _BULLET.sub("", p).strip()
    if p == "":
        return floor
    if p[-1] == "`":
        return 2 if (tick_runs(p) if ticks is None else ticks) % 2 else 0  # an opening backtick, or the end of an earlier span
    if p[-1] in "\"'":
        if COMMAND_KEY.search(p[:-1]):
            return 2  # run: "mcp-audit ..."
        return 2 if re.search(r"(?:Type(?:@\w+)?|run|exec\w*|spawn\w*|Popen|check_(?:output|call)|sh|bash|system|call|-c[\"']?,?|command|cmd)\s*\(?\s*[\"']$", p) else 1
    if prefix.endswith("=") or p.endswith(("$(", "&&", "||", "RUN", "CMD")):
        return 2
    if p.endswith((";", "sudo")):  # in a sentence these are ordinary marks and words
        return 2 if floor == 2 or (tick_runs(p) if ticks is None else ticks) % 2 else 1
    if p[-1] == "|":
        return 1 if table else 2
    if p[-1] == ":":
        return 2 if floor == 2 and _KEY_FIRST.match(p) and COMMAND_KEY.search(p) else 1  # "Useful commands: ..." is text
    if p[-1] == "=" and _KEY_FIRST.match(p) and COMMAND_KEY.search(p):
        return 2
    if _PROMPT.search(p) or re.fullmatch(r"(?:RUN|CMD|ENTRYPOINT)(?:\s+--[\w-]+=\S+)*", p) or (floor == 2 and re.search(r"(?:^|[\s;&|])[({]$", p)):
        return 2
    return 2 if floor == 2 and re.search(r"(?:^|[\s;])(?:then|do|run|exec)$", p) else 0


_NOTE = re.compile(r"\s*(?:(?:#|//)+|(?:rem\b|::|;)(?=\s))[!\s]*", re.I)  # also in batch and INI files
_ASSIGNED = re.compile(r"""(?:(?:^|(?<=[\s`"'(;&|]))[A-Za-z_]\w*=(?!=)(?:"[^"]*"|'[^']*'|[^\s"';&|]*)\s+){1,20}$""")  # FOO=1 BAR=2
# sudo -E, timeout 30, if ! ...: what follows is still a command
_STARTER = re.compile(
    r"""(?:^|(?<=[;&|({"'`:])|(?<=[;&|({"'`:]\s))(?:(?:sudo|time|nohup|nice|command|exec|env|timeout|call|(?<!&)&|if|!|then|do|else|while|until)(?:\s+--?[\w=-]+){0,5}(?:\s+\d+[smh]?)?\s+){1,6}$"""
)
_PROMPT = re.compile(r"(?:^|[\s`])[$>%❯]$|^(?:\([\w.-]+\)\s*)?(?:[\w.-]+@\S+\s?\S*[$#%]|PS(?:\s[^>]*)?>|\[[^\]]+@[^\]]+\][$#%]|(?:[\w.-]+|~\S*)[$]|\$>|[➜λ](?:\s+\S+)?|[A-Za-z]:\\[^>]*>)$")
_KEY_FIRST = re.compile(r"""^(?:-\s+)*(?:\{.*[{,]\s*)?["']?[\w.-]+["']?\s*:?[:=]$""")
_TAIL = 400
_WORD_BEFORE = re.compile(r"[A-Za-z]{2},?\s+$")
_SETTING = re.compile(r"""^\s*(?:-\s+)*["']?[\w.-]+["']?(?::|\s=)\s""")


def word_places(text: str, words: List[str]) -> Dict[int, str]:
    """Where each word starts in the text that shellish() made of them."""
    places, pos = {}, 0
    for word in words:
        places[pos] = word
        pos += len(shellish([word])) + 1
    return places


_QUOTED_TOOL = re.compile(r'"([^"\s]{1,200}[/\\](?:uvx?|npx|npm|pipx?[\d.]*|mcp-audits?)(?:\.(?:exe|cmd))?)"(?=[ \t]+[\w-])')  # "$VENV/bin/pip" install


# _uvx NAME_ in Markdown
_EMPHASIS = re.compile(r"(?<!\w)(_{1,2})((?:uvx?|npx|npm|pnpm|pnpx|yarn|bunx?|pipx?|mcp-audits?)[ \t][^_\n]{1,200})\1(?!\w)")
# After a wrapper that is not known, such as xargs or docker run IMAGE, one of these shows that mcp-audit is run. Also the old ones.
_A_COMMAND = re.compile(r"[ \t]+(?:scan|check|pin|shadow|watch|monitor|skills|skillscan|baseline|trust|trust-diff|lab|safeforge)(?![\w./:-])")


def unit_commands(unit: Unit) -> Iterator[Command]:
    """The commands of one unit, each with the line it starts on."""
    if unit.words:
        yield from find_commands(unit.line, unit.text, unit.floor, words=unit.words)
        return
    for text, floor in fenced(unit.text.replace("\xa0", " ").split("\n"), unit.floor):
        text = _QUOTED_TOOL.sub(r" \1 ", text)
        if floor < 2 and "_" in text:
            text = _EMPHASIS.sub(lambda m: " " * len(m.group(1)) + m.group(2) + " " * len(m.group(1)), text)
        for cmd in find_commands(unit.line, text, floor):
            at = bisect.bisect_right(unit.marks, cmd.start, key=lambda mark: mark[0])
            if at:
                cmd.line = unit.marks[at - 1][1]
            yield cmd


_TAKES_COMMANDS = {"concurrently", "nodemon"}  # as texts in quotes


def _starts_another(text: str, start: int, at: int, places: Dict[int, str], runs: str) -> bool:
    """Whether the launcher at `at` is a word of its own after the command, and not a part of a quoted value."""
    return at in places if places else runs in _TAKES_COMMANDS or open_quote(text[start:at]) is None


def find_commands(line_no: int, text: str, floor: int = 1, nested: bool = False, words: Optional[List[str]] = None) -> Iterator[Command]:
    """The commands in one line of text. `words` are its exact words, when the file gave them as a list."""
    places = word_places(text, words) if words else {}
    pos = counted = ticks = 0
    comment = floor == 2 and _NOTE.match(text) is not None
    setting = _SETTING.match(text)  # description: Use pip install ...
    text_value = setting is not None and not COMMAND_KEY.search(setting.group(0))
    while True:
        m = LAUNCHER_RE.search(text, pos)
        if not m:
            return
        launcher = m.group("l") or m.group("glued")
        bare = launcher.startswith("mcp-audit")
        ticks += tick_runs(text[counted : m.start()])
        counted = m.start()
        if m.start() <= _TAIL:
            prefix = text[: m.start()]
            level = context_level(prefix, floor, ticks)
        else:  # a long line: its end is enough, and reading it whole for each command would take for ever
            prefix = ("| " if floor < 2 and text.lstrip().startswith("|") else "x ") + text[m.start() - _TAIL : m.start()]
            level = context_level(prefix, 1 if comment else floor, ticks)
        if bare and _IS_A_VALUE.search(prefix):
            pos = m.end()
            continue
        runs = not bare or (_A_COMMAND.match(text, m.end()) is not None and not re.match(r"\s*(?:echo|printf)\b", prefix))
        if level == 0 and floor == 2 and not comment and runs and not text_value and not re.search("[\"'`#]", prefix):
            level = 2  # a shell line such as `timeout 30 uvx ...`
        exact = m.start() in places  # the whole word, with the path before the tool
        if exact:
            rest = [p for p in places if p >= m.end()]
            tokens, end = [places[p] for p in rest], len(text)
        elif level < 2:  # in a sentence the next command ends this one
            later = (LAUNCHER_RE if bare else _INSTALLER_RE).search(text, m.end())
            part = text[m.end() : later.start() if later else len(text)]
            tokens, end = tokenize(part)
            end += m.end()
        else:
            tokens, end = tokenize(text, m.end())
        cmd = build_command(launcher, tokens, line_no, re.sub(r"[ \t]{2,}|\t", " ", text[m.start() : end].strip()), level, exact, level < 2 and _WORD_BEFORE.search(prefix) is not None)
        pos = max(end, m.end())
        if cmd is not None:
            cmd.start = m.start("l") if m.group("l") else m.start()
            yield cmd
            if cmd.run_command and not nested:  # npx SOME-TOOL uvx OUR-PACKAGE: a runner can start another one
                inner = next((n for n in _INSTALLER_RE.finditer(text, m.end(), end) if _starts_another(text, m.end(), n.start(), places, cmd.run_command)), None)
                if inner:
                    own = [places[p] for p in places if p >= inner.start()] if inner.start() in places else None
                    for second in find_commands(line_no, text[inner.start() : end], 2, nested=True, words=own):
                        second.level = level
                        second.start += inner.start()
                        yield second
