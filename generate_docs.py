#!/usr/bin/env python3
"""Generate docs.json and a documentation site from Hammerspoon-style docstrings in init.lua."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

from markdown_it import MarkdownIt


def _repo_url(repo_root: Path) -> str:
    try:
        raw = subprocess.check_output(
            ["git", "remote", "get-url", "origin"],
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except subprocess.CalledProcessError:
        return ""
    # Convert SSH (git@github.com:owner/repo.git) to HTTPS
    m = re.match(r"git@([^:]+):(.+?)(?:\.git)?$", raw)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    # Strip embedded credentials (e.g. https://x-access-token:TOKEN@github.com/...)
    m = re.match(r"https://(?:[^@/]+@)?(.+)", raw)
    if m:
        raw = f"https://{m.group(1)}"
    return raw.removesuffix(".git")


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def extract_blocks(source: str) -> list[tuple[int, list[str]]]:
    """Return docstring blocks as (first line number, content lines).

    A docstring line is exactly ``---`` or starts with ``--- ``; the prefix is
    removed and any further indentation is kept, so nested lists and wrapped
    lines survive. ``----`` rules and ``---@`` annotations are not docstrings.
    """
    blocks: list[tuple[int, list[str]]] = []
    current: list[str] = []
    start = 0

    for lineno, raw_line in enumerate(source.splitlines(), start=1):
        line = raw_line.rstrip()
        if line == "---" or line.startswith("--- "):
            if not current:
                start = lineno
            current.append(line[4:])
        elif current:
            blocks.append((start, current))
            current = []

    if current:
        blocks.append((start, current))

    return blocks


# Display order in the page.
_ITEM_TYPES = (
    "Variable",
    "Constant",
    "Field",
    "Constructor",
    "Method",
    "Function",
    "Command",
    "Deprecated",
)

_SECTIONS = {
    "Parameters:": "parameters",
    "Returns:": "returns",
    "Notes:": "notes",
    "Examples:": "examples",
}

_SIGNATURE_RE = re.compile(r"^(\w+)([.:])(\w+)")


def _trim_blank(lines: list[str]) -> list[str]:
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def _first_paragraph(lines: list[str]) -> str:
    para: list[str] = []
    for line in _trim_blank(lines):
        if not line.strip():
            break
        para.append(line.strip())
    return " ".join(para)


def parse_sections(body: list[str]) -> dict:
    """Split an item body (after the type line) into description and sections.

    Section contents are kept as raw lines, as in Hammerspoon's own docs.json,
    so wrapped and nested bullets are preserved.
    """
    desc_lines: list[str] = []
    sections: dict[str, list[str]] = {key: [] for key in _SECTIONS.values()}
    current = desc_lines

    for line in body:
        key = _SECTIONS.get(line.strip())
        if key:
            current = sections[key]
        else:
            current.append(line)

    desc_lines = _trim_blank(desc_lines)
    return {
        "desc": _first_paragraph(desc_lines),
        "stripped_doc": "\n".join(desc_lines),
        **{key: _trim_blank(lines) for key, lines in sections.items()},
    }


def extract_version(source: str) -> str:
    """Extract obj.version value from Lua source, or empty string if absent."""
    m = re.search(r'^obj\.version\s*=\s*"([^"]+)"', source, re.MULTILINE)
    return m.group(1) if m else ""


def parse_module(blocks: list[tuple[int, list[str]]]) -> dict:
    """Parse all blocks into a structured module dict.

    Problems found along the way are collected in ``module["warnings"]`` as
    ``(line number, message)`` pairs.
    """
    module: dict = {
        "name": "",
        "version": "",
        "desc": "",
        "doc": "",
        "items": [],
        "warnings": [],
    }

    def warn(lineno: int, msg: str) -> None:
        module["warnings"].append((lineno, msg))

    for lineno, block in blocks:
        if not block:
            continue
        first = block[0].strip()

        m = re.match(r"^=== (\w+) ===$", first)
        if m:
            module["name"] = m.group(1)
            body = _trim_blank(block[1:])
            module["doc"] = "\n".join(body)
            module["desc"] = _first_paragraph(body)
            continue

        m = _SIGNATURE_RE.match(first)
        if not m:
            if first:
                warn(lineno, f"skipping docstring with unrecognised signature: {first}")
            continue
        if module["name"] and m.group(1) != module["name"]:
            warn(lineno, f"{first}: expected prefix {module['name']!r}")

        head = _trim_blank(block[1:])
        if not head or head[0].strip() not in _ITEM_TYPES:
            warn(lineno, f"{first}: no type line, skipping")
            continue
        item_type = head[0].strip()
        body = head[1:]

        sections = parse_sections(body)
        module["items"].append(
            {
                "name": m.group(3),
                "type": item_type,
                "signature": first,
                "doc": "\n".join(_trim_blank(body)),
                **sections,
            }
        )

    return module


def to_json(module: dict) -> str:
    """Serialise in the shape Hammerspoon's hs.doc reads from a Spoon's docs.json."""
    payload = [
        {
            **{key: module[key] for key in ("name", "version", "desc", "doc")},
            "type": "Module",
            "items": [{**item, "def": item["signature"]} for item in module["items"]],
        }
    ]
    return json.dumps(payload, indent=2)


# ---------------------------------------------------------------------------
# Page rendering
#
# Headings are Markdown so Zensical builds the contents list and search from
# them. Docstring bodies are rendered here, as CommonMark, and embedded as HTML:
# Python-Markdown would flatten their two-space nested lists.
# ---------------------------------------------------------------------------

# The coloured kind label of each entry, in its heading and in the contents.
_BADGES = {
    "Variable": ("var", "#3b82f6"),
    "Constant": ("const", "#f59e0b"),
    "Field": ("field", "#3b82f6"),
    "Constructor": ("ctor", "#ec4899"),
    "Method": ("meth", "#8b5cf6"),
    "Function": ("func", "#06b6d4"),
    "Command": ("cmd", "#ef4444"),
    "Deprecated": ("depr", "#6b7280"),
}
_CALLABLE = {"Constructor", "Method", "Function"}

_BADGE_CSS = """\
.badge {
  display: inline-block;
  margin-right: 0.4em;
  padding: 0 0.35em;
  border-radius: 0.2rem;
  font: 600 0.7em/1.6 var(--md-code-font-family, monospace);
  vertical-align: middle;
}
""" + "".join(
    f".badge-{name} {{ color: {color}; background: {color}1f; }}\n"
    f'.badge-{name}::after {{ content: "{name}"; }}\n'
    for name, color in _BADGES.values()
)

# Light and dark follow the system, with a button to switch.
_THEME = """\

[project.theme]
features = ["content.code.copy", "toc.follow"]

[[project.theme.palette]]
media = "(prefers-color-scheme: light)"
scheme = "default"
toggle.icon = "lucide/sun"
toggle.name = "Switch to dark mode"

[[project.theme.palette]]
media = "(prefers-color-scheme: dark)"
scheme = "slate"
toggle.icon = "lucide/moon"
toggle.name = "Switch to light mode"
"""

_md = MarkdownIt("commonmark", {"linkify": True}).enable("linkify")


def _markdown(lines: list[str] | str) -> str:
    text = lines if isinstance(lines, str) else "\n".join(lines)
    return _md.render(textwrap.dedent(text))


def _parameters_markdown(lines: list[str]) -> str:
    """Render a Parameters section, setting each top-level name in code."""
    text = textwrap.dedent("\n".join(lines))
    text = re.sub(r"^([*-] )(\w+)( - )", r"\1`\2`\3", text, flags=re.MULTILINE)
    return _markdown(text)


def _block(html: str) -> str:
    return f"<div>\n{html.strip()}\n</div>"


def _overview_lines(doc: str) -> list[str]:
    """The module doc minus its first paragraph (shown under the title)."""
    lines = _trim_blank(doc.splitlines())
    while lines and lines[0].strip():
        lines.pop(0)
    return _trim_blank(lines)


def _item_parts(item: dict) -> list[str]:
    body = [_markdown(item["stripped_doc"])]
    for key in _SECTIONS.values():
        if item[key]:
            render = _parameters_markdown if key == "parameters" else _markdown
            body += [f"<p><strong>{key.capitalize()}</strong></p>", render(item[key])]
    fence = f"```lua\n{item['signature']}\n```"
    return [fence, _block("".join(body)), "---"]


_SUCCESSORS = {
    "AppBadgeWatcher.spoon": "AppBadgeWatcher.spoon2",
    "AppLauncher.spoon": "AppLauncher.spoon2",
    "AppSpecificHotkeys.spoon": "AppSpecificHotkeys.spoon2",
    "AudioPilot.spoon": "AudioPilot.spoon2",
    "AutoCloseApps.spoon": "AutoCloseApps.spoon2",
    "Fastmail2Todoist.spoon": "Capture2Todoist.spoon2",
    "MacWatcher.spoon": "MacWatcher.spoon2",
    "ProcessWatcher.spoon": "ProcessWatcher.spoon2",
    "RangeLock.spoon": "RangeLock.spoon2",
    "TeamsControl.spoon": "TeamsControl.spoon2",
}


def _successor_notice(repo_url: str) -> str:
    owner_url, _, repo = repo_url.rpartition("/")
    successor = _SUCCESSORS.get(repo)
    if not successor:
        return ""
    return f"""\
!!! warning "Hammerspoon 2 has been released"

    This Spoon is for Hammerspoon 1 and is no longer maintained.
    Use [{successor}]({owner_url}/{successor}) instead."""


def to_markdown(module: dict, repo_url: str) -> str:
    # One page per Spoon: a site navigation sidebar would only repeat its title.
    parts = ["---\nhide:\n  - navigation\n---", f"# {module['name']}"]
    notice = _successor_notice(repo_url)
    if notice:
        parts.append(notice)
    if module["desc"]:
        parts.append(_block(_markdown(module["desc"])))
    # Unstamped local builds carry a placeholder like "dev"; don't show it.
    if module["version"][:1].isdigit():
        parts.append(f"Version {module['version']}")
    if repo_url:
        parts.append(
            f"[GitHub]({repo_url}) · [Latest release]({repo_url}/releases/latest)"
        )
    overview = _overview_lines(module["doc"])
    if overview:
        parts += ["## Overview", _block(_markdown(overview))]

    anchors: set[str] = set()
    for type_name in _ITEM_TYPES:
        items = [i for i in module["items"] if i["type"] == type_name]
        if items:
            parts.append(f"## {type_name}s")
        for item in items:
            anchor = item["name"]
            if anchor in anchors:
                anchor = f"{anchor}-{type_name.lower()}"
            anchors.add(anchor)
            badge = f'<span class="badge badge-{_BADGES[type_name][0]}"></span>'
            call = "()" if type_name in _CALLABLE else ""
            parts.append(f"### {badge} {item['name']}{call} {{ #{anchor} }}")
            parts += _item_parts(item)
    return "\n\n".join(parts) + "\n"


def to_config(module: dict, repo_url: str) -> str:
    """zensical.toml for the page. JSON strings are valid TOML strings."""
    settings = {
        "site_name": module["name"],
        "site_description": module["desc"],
        "docs_dir": "src",
        "site_dir": "site",
        "extra_css": ["badges.css"],
    }
    if repo_url:
        settings["repo_url"] = repo_url
        settings["repo_name"] = "/".join(repo_url.split("/")[-2:])
    lines = [f"{key} = {json.dumps(value)}" for key, value in settings.items()]
    return "\n".join(["[project]", *lines]) + "\n" + _THEME


def build_site(module: dict, repo_url: str, out_dir: Path) -> None:
    """Build the page with Zensical and copy it into out_dir."""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "src").mkdir()
        (work / "src" / "index.md").write_text(to_markdown(module, repo_url))
        (work / "src" / "badges.css").write_text(_BADGE_CSS)
        (work / "zensical.toml").write_text(to_config(module, repo_url))
        subprocess.run(
            [sys.executable, "-m", "zensical", "build", "--clean", "--strict"],
            cwd=work,
            check=True,
        )
        shutil.copytree(work / "site", out_dir, dirs_exist_ok=True)


def main() -> None:
    repo_root = Path.cwd()
    lua_file = repo_root / "init.lua"
    out_dir = repo_root / "docs"
    out_dir.mkdir(exist_ok=True)

    source = lua_file.read_text()
    blocks = extract_blocks(source)
    module = parse_module(blocks)
    module["version"] = extract_version(source)

    for lineno, msg in module["warnings"]:
        print(f"{lua_file.name}:{lineno}: warning: {msg}", file=sys.stderr)

    if not module["name"]:
        print(
            "ERROR: No module header (=== Name ===) found in init.lua", file=sys.stderr
        )
        sys.exit(1)

    repo_url = _repo_url(repo_root)

    json_path = out_dir / "docs.json"
    json_path.write_text(to_json(module))
    print(f"Wrote {json_path}")

    build_site(module, repo_url, out_dir)
    print(f"Wrote {out_dir / 'index.html'}")


if __name__ == "__main__":
    main()
