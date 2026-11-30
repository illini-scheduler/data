# Illini Scheduler data: read the public sources, build data/illini.db and export the site's JSON.
PY ?= python3
SUBJECTS ?= all
TERMS ?=
SOURCE ?= auto
PYTEST_ARGS ?=
SITE_REPO ?= https://github.com/illini-scheduler/illini-scheduler

.PHONY: help site availability-files data data-quick export test lint typecheck clean

help:
	@echo "make site        - clone the site's repository into site/ (the pipeline reads web/lib/terms.ts and search.ts)"
	@echo "make data        - download sources, build data/illini.db, export web/public/data"
	@echo "make data-quick  - same, but only CS,MATH,STAT,RHET (fast)"
	@echo "make export      - export again from data/illini.db, without fetching"
	@echo "make test        - pytest"
	@echo "make lint        - ruff + mypy"

# Cloned once; `rm -rf site` and run again for a newer copy. CI checks it out itself.
site:
	@[ -d site/web/lib ] || git clone -q --depth 1 $(SITE_REPO) site

# The seat availability files come from the `availability` branch; offline, the pipeline reads course pages instead
availability-files:
	-bash tools/availability-files.sh fetch

data: site availability-files
	$(PY) -m pipeline.run --subjects $(SUBJECTS) --source $(SOURCE) $(if $(TERMS),--terms $(TERMS),)

data-quick: site availability-files
	$(PY) -m pipeline.run --subjects CS,MATH,STAT,RHET

export:
	$(PY) -m pipeline.run --export-only

# CI runs pytest in parallel (PYTEST_ARGS="-n auto", pytest-xdist); on a laptop it runs on one core
test: site
	$(PY) -m pytest -q $(PYTEST_ARGS)

lint: typecheck
	ruff check pipeline tools

typecheck:
	mypy

clean:
	rm -rf data/raw data/illini.db web/public/data
