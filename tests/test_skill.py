"""The skill for coding agents (scripts/build_skill.py, plans/agent-skill.md): it builds from the docs, every link
and anchor resolves, and the docs' Docusaurus markup doesn't leak into it."""

import importlib.util
import zipfile
from pathlib import Path, PurePosixPath

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("build_skill", ROOT / "scripts" / "build_skill.py")
build_skill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_skill)


@pytest.mark.timeout(30)
def test_the_skill_builds_from_the_docs(tmp_path):
    skill = build_skill.build(tmp_path)
    version = build_skill.version_of(build_skill.Source(None))
    text = (skill / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\nname: duckstring\n")
    assert f"# Duckstring {version}" in text and "{{version}}" not in text

    references = sorted((skill / "references").rglob("*.md"))
    docs = ROOT / "docs" / "docs"
    assert len(references) == len([p for p in docs.rglob("*.md")])  # every page but the docs home (index.mdx)
    for page in references:
        body = page.read_text(encoding="utf-8")
        assert body.startswith("# "), page
        assert "<figure" not in body and "<video" not in body and "\n:::" not in body, page

    zipped = tmp_path / "skill.zip"
    build_skill.write_zip(skill, zipped)
    names = zipfile.ZipFile(zipped).namelist()
    assert "duckstring/SKILL.md" in names and "duckstring/references/quickstart.md" in names


def test_markup_is_converted():
    page = (
        "---\ntitle: A page\n---\n\nIntro.\n\n:::warning[Mind this]\nCareful.\n:::\n\n"
        '<figure class="ds-figure">\n  <img src="/img/x.webp" alt="x" />\n'
        "  <figcaption>The <code>reports</code> Pond &amp; more.</figcaption>\n</figure>\n\n"
        "```text\n:::not an admonition\n```\n"
    )
    out = build_skill.convert(page)
    assert out.startswith("# A page\n")
    assert "> **Warning: Mind this**\n>\n> Careful." in out
    assert "*Figure: The `reports` Pond & more.*" in out
    assert ":::not an admonition" in out


def test_links_outside_the_skill_go_to_the_docs_site():
    docs = {PurePosixPath("index.mdx"), PurePosixPath("guides/a.md")}
    text = "See [home](../index.mdx#start) and [a](a.md) and `[code](x.md)`."
    out = build_skill.relink(PurePosixPath("guides/a.md"), text, {PurePosixPath("guides/a.md")}, docs)
    assert "[home](https://docs.duckstring.com/#start)" in out and "[a](a.md)" in out and "[code](x.md)" in out
    with pytest.raises(build_skill.SkillError):
        build_skill.relink(PurePosixPath("guides/a.md"), "[gone](gone.md)", set(), docs)


def test_broken_links_and_unindexed_pages_are_refused():
    files = {
        PurePosixPath("SKILL.md"): "[a](references/a.md#nope) [b](references/b.md)",
        PurePosixPath("references/a.md"): "# A\n\n## Real one\n\n```\n# not a heading\n```\n",
    }
    problems = build_skill.check_links(files)
    assert any("#nope" in p for p in problems) and any("b.md: no such file" in p for p in problems)
    assert build_skill.anchors(files[PurePosixPath("references/a.md")]) == {"a", "real-one"}
    assert build_skill.slug("`pond deploy`") == "pond-deploy"
    assert build_skill.slug("A merge's (odd) name: v2.0") == "a-merges-odd-name-v20"
