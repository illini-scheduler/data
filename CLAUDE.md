# Instructions for AI coding tools

Read by AI coding tools working on Illini Scheduler's data. AGENTS.md is a copy of this file: change both together.
README.md has what's here and the rules; they apply to you too. The site's repository,
[illini-scheduler/illini-scheduler](https://github.com/illini-scheduler/illini-scheduler), has the full project rules
in its CLAUDE.md and CONTRIBUTING.md; where they disagree with this file, those win.

## Every session

```sh
git fetch origin
git switch main && git pull --ff-only
git switch <branch> && git merge main   # the branch you're working on, if it isn't main
```

## Commands

`make site` once, then `make test`, `make lint` and `make data-quick` (README.md). Keep the load on the person's laptop
light: run single test files while working and leave the full run to CI.

## Rules

- Facts the site shows are copied word for word from their source or parsed by tested code. Never write, guess or
  fill them in from memory. If a source can't be read, leave the data empty and say so.
- Nothing behind a NetID login (Self-Service, Canvas, DARS) is ever fetched or scraped.
- A new exported field needs a row in the site repository's `docs/API.md` (merged there first; the tests read it from
  `site/`); renaming or removing one also raises `DATA_FORMAT` in
  `pipeline/export.py`.
- Fixtures are saved from the real source with the commands in `fixtures/README.md`, never edited by hand.
- Don't commit, push, open pull requests or comment on issues unless the person asked. Commit messages: one imperative
  line under ~72 characters; the `data:` prefix is reserved for the bots.
