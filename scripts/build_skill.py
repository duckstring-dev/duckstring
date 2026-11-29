"""Build the Duckstring skill for coding agents (plans/agent-skill.md).

The skill is `skills/duckstring/SKILL.md` (hand-written) plus `references/`, the docs pages of the same version
copied from `docs/docs/` and turned into plain Markdown: front matter, admonitions and figures converted, links
to pages outside the skill pointed at the docs site. Every link is checked, anchors included, and every
reference page must appear in SKILL.md.

    python scripts/build_skill.py --out DIR [--zip PATH] [--ref REF]

writes `DIR/duckstring/`. With `--ref` the docs, SKILL.md and version come from that git ref (SKILL.md from the
working tree when the ref has none, as for a release made before the skill existed).
"""

from __future__ import annotations

import argparse
import html
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
DOCS = PurePosixPath("docs/docs")
SKILL = PurePosixPath("skills/duckstring/SKILL.md")
SITE = "https://docs.duckstring.com"
# The docs pages in the skill: everything an agent builds or operates with. The docs home (index.mdx) is a
# landing page with no content of its own.
INCLUDE = ("quickstart.md", "concepts/", "guides/", "reference/")

_LINK = re.compile(r"(!?)\[([^\]]*)\]\(([^)\s]+)\)")
_FENCE = re.compile(r"^\s*(```|~~~)")


class SkillError(Exception):
    """The skill can't be built as it stands (a broken link, a page missing from the index)."""


# ── Reading the sources ─────────────────────────────────────────────────────────────────────────────────────────


class Source:
    """The repo's files at a git ref, or in the working tree when the ref is None."""

    def __init__(self, ref: str | None):
        self.ref = ref

    def list(self, prefix: PurePosixPath) -> list[PurePosixPath]:
        if self.ref is None:
            base = ROOT / prefix
            return sorted(PurePosixPath(p.relative_to(ROOT).as_posix()) for p in base.rglob("*") if p.is_file())
        out = subprocess.run(["git", "ls-tree", "-r", "--name-only", self.ref, "--", str(prefix)],
                             cwd=ROOT, check=True, capture_output=True, text=True).stdout
        return sorted(PurePosixPath(line) for line in out.splitlines() if line)

    def read(self, path: PurePosixPath) -> str | None:
        if self.ref is None:
            p = ROOT / path
            return p.read_text(encoding="utf-8") if p.is_file() else None
        done = subprocess.run(["git", "show", f"{self.ref}:{path}"], cwd=ROOT, capture_output=True, text=True)
        return done.stdout if done.returncode == 0 else None


def version_of(src: Source) -> str:
    text = src.read(PurePosixPath("pyproject.toml"))
    if text is None:
        raise SkillError("no pyproject.toml")
    # Not tomllib: it's Python 3.11+, and Duckstring supports 3.10.
    m = re.search(r'^\[project\]\s*$.*?^version\s*=\s*"([^"]+)"', text, flags=re.M | re.S)
    if not m:
        raise SkillError("no [project] version in pyproject.toml")
    return m.group(1)


# ── Converting a docs page ──────────────────────────────────────────────────────────────────────────────────────


def _front_matter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    meta = {}
    for line in text[4:end].splitlines():
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip()] = value.strip().strip("'\"")
    return meta, text[end + 5:]


def _inline_html(fragment: str) -> str:
    """A caption's inline HTML as Markdown: <code> to backticks, other tags dropped, entities decoded."""
    fragment = re.sub(r"<code>(.*?)</code>", r"`\1`", fragment, flags=re.S)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return " ".join(html.unescape(fragment).split())


def _figure(block: str) -> str:
    caption = re.search(r"<figcaption>(.*?)</figcaption>", block, flags=re.S)
    if caption:
        return f"*Figure: {_inline_html(caption.group(1))}*"
    label = re.search(r'(?:alt|aria-label)="([^"]*)"', block)
    return f"*Figure: {html.unescape(label.group(1))}*" if label else ""


def convert(text: str) -> str:
    """A docs page as plain Markdown (links untouched; see `relink`)."""
    meta, body = _front_matter(text)
    lines = body.split("\n")
    out: list[str] = []
    fenced = False
    in_admonition = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if _FENCE.match(line):
            fenced = not fenced
        if not fenced:
            if line.strip().startswith("<figure"):
                j = i
                while "</figure>" not in lines[j]:
                    j += 1
                    if j == len(lines):
                        raise SkillError("a <figure> with no </figure>")
                out.append(_figure("\n".join(lines[i:j + 1])))
                i = j + 1
                continue
            m = re.match(r"^:::(\w+)(?:\[(.*)\])?\s*$", line)
            if m and not in_admonition:
                kind = m.group(1).capitalize()
                out.append(f"> **{kind}: {m.group(2)}**" if m.group(2) else f"> **{kind}**")
                out.append(">")
                in_admonition = True
                i += 1
                continue
            if line.strip() == ":::" and in_admonition:
                in_admonition = False
                i += 1
                continue
        out.append((f"> {line}" if line.strip() else ">") if in_admonition else line)
        i += 1
    if in_admonition:
        raise SkillError("an admonition with no closing :::")
    result = "\n".join(out).strip("\n") + "\n"
    if meta.get("title") and not re.match(r"#\s", result.lstrip()):
        result = f"# {meta['title']}\n\n{result}"
    return result


# ── Links and anchors ───────────────────────────────────────────────────────────────────────────────────────────


def slug(heading: str) -> str:
    """The anchor Docusaurus (github-slugger) gives a heading."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)  # a link's text only
    text = text.replace("`", "").strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(markdown: str) -> set[str]:
    found: set[str] = set()
    counts: dict[str, int] = {}
    fenced = False
    for line in markdown.split("\n"):
        if _FENCE.match(line):
            fenced = not fenced
            continue
        m = None if fenced else re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", line)
        if m:
            base = slug(m.group(1))
            n = counts.get(base, 0)
            counts[base] = n + 1
            found.add(base if n == 0 else f"{base}-{n}")
    return found


def _links(markdown: str):
    """(start, end, target) for every Markdown link outside code."""
    fenced = False
    offset = 0
    for line in markdown.split("\n"):
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced:
            stripped = re.sub(r"`[^`]*`", lambda m: " " * len(m.group(0)), line)  # not links inside code spans
            for m in _LINK.finditer(stripped):
                yield offset + m.start(3), offset + m.end(3), line[m.start(3):m.end(3)]
        offset += len(line) + 1


def _external(target: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9+.-]*:", target)) or target.startswith("//")


def _resolve(page: PurePosixPath, target: str) -> PurePosixPath:
    parts: list[str] = []
    for part in (page.parent / target).parts:
        if part == "..":
            if not parts:
                raise SkillError(f"{page}: link {target} leaves the docs")
            parts.pop()
        elif part != ".":
            parts.append(part)
    return PurePosixPath(*parts)


def _site_url(doc: PurePosixPath, anchor: str) -> str:
    path = doc.with_suffix("").as_posix()
    if path == "index":
        path = ""
    elif path.endswith("/index"):
        path = path[: -len("/index")]
    return f"{SITE}/{path}" + (f"#{anchor}" if anchor else "")


def relink(page: PurePosixPath, markdown: str, included: set[PurePosixPath], docs: set[PurePosixPath]) -> str:
    """Point links to docs pages left out of the skill at the docs site. `page` and the paths are docs-relative."""
    edits = []
    for start, end, target in _links(markdown):
        if _external(target) or target.startswith("#"):
            continue
        path, _, anchor = target.partition("#")
        doc = _resolve(page, path)
        if doc in included:
            continue
        if doc not in docs:
            raise SkillError(f"{page}: link to {target}, which isn't a docs page")
        edits.append((start, end, _site_url(doc, anchor)))
    for start, end, url in reversed(edits):
        markdown = markdown[:start] + url + markdown[end:]
    return markdown


def check_links(files: dict[PurePosixPath, str]) -> list[str]:
    """Every relative link between the skill's files must reach a file, and a heading when it names one."""
    heads = {path: anchors(text) for path, text in files.items()}
    problems = []
    for page, text in files.items():
        for _, _, target in _links(text):
            if _external(target):
                continue
            path, _, anchor = target.partition("#")
            try:
                doc = _resolve(page, path) if path else page
            except SkillError as exc:
                problems.append(str(exc))
                continue
            if doc not in files:
                problems.append(f"{page}: link to {target}: no such file")
            elif anchor and anchor not in heads[doc]:
                problems.append(f"{page}: link to {target}: no heading #{anchor} there")
    return problems


# ── The build ───────────────────────────────────────────────────────────────────────────────────────────────────


def build(out: Path, ref: str | None = None) -> Path:
    """Write the skill to `out/duckstring/`, replacing what is there, and return that directory."""
    src = Source(ref)
    version = version_of(src)
    skill = src.read(SKILL) if ref is not None else None
    if skill is None:
        skill = (ROOT / SKILL).read_text(encoding="utf-8")

    docs = {PurePosixPath(*p.parts[2:]) for p in src.list(DOCS)}
    pages = sorted(p for p in docs if p.suffix == ".md" and p.as_posix().startswith(INCLUDE))
    if not pages:
        raise SkillError("no docs pages found")
    included = set(pages)

    files: dict[PurePosixPath, str] = {PurePosixPath("SKILL.md"): skill.replace("{{version}}", version)}
    for page in pages:
        text = relink(page, convert(src.read(DOCS / page) or ""), included, docs)
        files[PurePosixPath("references") / page] = text

    problems = check_links(files)
    linked = {_resolve(PurePosixPath("SKILL.md"), t.partition("#")[0]) for _, _, t in _links(files[PurePosixPath("SKILL.md")])
              if not _external(t)}
    problems += [f"SKILL.md doesn't link to {p}" for p in files if p.parts[0] == "references" and p not in linked]
    if problems:
        raise SkillError("the skill doesn't check out:\n  " + "\n  ".join(problems))

    target = out / "duckstring"
    if target.exists():
        shutil.rmtree(target)
    for path, text in files.items():
        dest = target / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
    return target


def write_zip(skill_dir: Path, path: Path) -> None:
    """The skill folder as a zip with `duckstring/` at its root, with fixed timestamps so a rebuild is identical."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for file in sorted(p for p in skill_dir.rglob("*") if p.is_file()):
            info = zipfile.ZipInfo(f"duckstring/{file.relative_to(skill_dir).as_posix()}", (2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, file.read_bytes())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the Duckstring skill for coding agents.")
    parser.add_argument("--out", type=Path, required=True, help="Directory to write duckstring/ into.")
    parser.add_argument("--zip", type=Path, help="Also write the skill as a zip here.")
    parser.add_argument("--ref", help="A git ref to build from (default: the working tree).")
    args = parser.parse_args(argv)
    try:
        skill_dir = build(args.out, args.ref)
    except SkillError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.zip:
        write_zip(skill_dir, args.zip)
    print(f"Built the skill for Duckstring {version_of(Source(args.ref))} in {skill_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
