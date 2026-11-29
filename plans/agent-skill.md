# A Duckstring skill for coding agents

Agreed with the author 2026-11-30. A skill that lets a coding agent build Ponds and Apps correctly from
the start, made mostly from the docs and released with each version. Its first user is Duckstring Cloud's
agent handoff (the private repo's `plans/agent-handoff.md`), where the brief names the version and tells
the agent to install the matching skill. It works the same for anyone building on open-source Duckstring.
(`plans/agents.md`, from July, is an older and broader backlog; this doesn't depend on it.)

## Decisions

- **Mostly the docs.** The references are the docs pages, copied at build time. The docs stay the source
  of truth, and this adds no third copy to keep in step with the docstrings and the docs.
- **Version-matched.** Each release builds the skill from that release's docs. The agent installs the
  skill for the version it was told to use.
- **No CLI or Catchment changes.**

## Layout

```
skills/duckstring/
  SKILL.md            # hand-written, short
  references/         # generated, not checked in
    concepts/*.md
    guides/*.md
    reference/{cli,python,...}/*.md
scripts/build_skill.py
```

`SKILL.md` holds:

- The front matter: name `duckstring`, and a description that triggers on building or changing Ponds,
  Ripples, Trickles, Apps, `pond.toml`, or working with a Catchment through the CLI.
- The working loop: scaffold, test locally with Puddles and `pond run`, `pond check`, deploy, Refresh,
  confirm with `status` and `runs`, read `app logs` when an App misbehaves.
- An index from task to reference page ("an incremental join: guides/joins_with_the_builder.md").
- Short pointers to the rules agents get wrong, each a link to the docs page that states it (results read
  to the end, no replacement scans, a `uv.lock` beside `pyproject.toml`, `-c` on every command when
  several Catchments are registered). If a rule isn't in the docs, fix the docs first; the skill only
  points at it.

## The build (`scripts/build_skill.py`)

- Copies `docs/docs/{concepts,guides,reference}/**/*.md` into `references/`, skipping `index.mdx` (the
  docs home).
- Strips Docusaurus front matter (keeping the title as the first heading) and admonition syntax.
- Turns each `<figure class="ds-figure">` into its caption as a line of text. 15 pages have figures.
- Rewrites docs links (`/docs/guides/x`, `../guides/x.md`) into relative links between reference files,
  and absolute ones to `https://docs.duckstring.com/...`.
- Checks that every reference file appears in `SKILL.md`'s index and every index link resolves; fails
  the build otherwise.

The docs are about 580 KB of Markdown. An agent loads pages as it needs them, so all of them go in,
including the cloud compute guides.

## Publishing

- `release.yml` builds `duckstring-skill-<version>.zip` (the `duckstring/` folder) and attaches it to the
  GitHub Release, so a brief can name
  `https://github.com/duckstring-dev/duckstring/releases/download/v<version>/duckstring-skill-<version>.zip`.
  Release candidates have no GitHub Release; the Cloud only uses final versions.
- The wheel also carries it, at `duckstring/.agents/skills/duckstring/` (package data, checked in the
  "Verify wheel contents" step), the convention FastAPI and Typer already follow. An agent with
  Duckstring installed can find it there without the download.
- Installing it is the agent's step, written in the brief: unpack into the project folder where the agent
  loads skills (`.claude/skills/` for Claude Code, `.agents/skills/` otherwise), then read `SKILL.md`
  straight away, since a running session may not pick up a new skill until it restarts.
- A Claude Code plugin marketplace entry in this repo can come later, for people who want it installed
  before they have a plan.
- **0.9.0 gets one after the fact** (decided 2026-11-30). The Cloud's Catchments run 0.9.0, so a 0.9.0
  skill is needed whatever happens next, and it has to be built from the `v0.9.0` docs to match.
  `build_skill.py` takes a ref: build from `v0.9.0` and upload the zip to the existing 0.9.0 GitHub
  Release (`gh release upload`, with the author's go-ahead at that step). PyPI files can't change, so the
  copy in the wheel starts with whichever release comes next; there's no release just for the skill.

## Tests

`tests/test_skill.py` runs the build into a temporary directory and checks the index and links, and that
no reference keeps raw `<figure>` HTML or front matter.

## Docs

One short guide, "Building with a coding agent": where the skill is, how to install it, and that it
matches the version. It goes under Guides, not on the landing page.

## As built (2026-11-30)

On branch `agent-skill`. `skills/duckstring/SKILL.md`, `scripts/build_skill.py`, `tests/test_skill.py`, and
`release.yml` (builds the skill into the package and as `dist-skill/duckstring-skill-<version>.zip`, checks the
wheel carries `SKILL.md`, attaches the zip to the GitHub Release); `pyproject.toml` package data
`.agents/skills/**/*`; `src/duckstring/.agents/` gitignored. A local wheel build carried all 62 files.

- The build checks every relative link and anchor (github-slugger rules) across SKILL.md and the references, and
  that SKILL.md links every reference page. The docs passed as they are: 288 anchored links, none broken.
- Admonitions become blockquotes (`> **Warning: title**`), figures their caption (`*Figure: …*`). Links stay
  relative because the references keep the docs' folder layout; only links to pages left out (the docs home) go to
  docs.duckstring.com. The version is read with a regex, since `tomllib` is Python 3.11+.
- `--ref v0.9.0` builds from the tag; its output is identical to the working tree's, since HEAD is `v0.9.0`.

Found while writing SKILL.md, not acted on (each is a docs or CLI question for the author):

- `pond demo` asks for confirmation and aborts without a terminal; it takes `-y`. `catchment connect` asks
  whether to make the new one the default, with no way to decline except piping `n`.
- MISTAKES.md patterns with no docs page to point at, so SKILL.md leaves them out: an Inlet should bring its tables
  up to date in one Run rather than page a backlog across Runs (1, 3), and give two tables read by each other's
  keys the same retention clock (14).
- `guides/ingesting_data.md` says an Inlet's freshness is "the time the run was requested"; since 2026-11-11 the
  engine stamps the Run's start (AGENT_REFERENCE, Orchestration model).
