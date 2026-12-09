PY ?= .venv/bin/python

.PHONY: all install fetch ingest index eval-retrieval eval check grade calibrate test run agent-eval agent-eval-dry corpus up down serve security-eval bench bench-dry

# One command from a fresh clone: download docs, ingest, compare retrieval, run answer evals.
all: install fetch ingest eval-retrieval eval

install:
	test -d .venv || python3.12 -m venv .venv
	$(PY) -m pip install -q -r requirements-dev.txt

fetch:
	$(PY) main.py fetch

ingest:
	$(PY) main.py ingest

index:
	$(PY) main.py index

eval-retrieval:
	$(PY) main.py eval-retrieval

eval:
	$(PY) main.py eval

# What CI runs: production retrieval + answer evals, exit 1 below thresholds.
check:
	$(PY) main.py eval-retrieval --check
	$(PY) main.py eval

grade:
	$(PY) main.py grade

calibrate:
	$(PY) main.py calibrate

test:
	$(PY) -m pytest -q

# One question on the keyboard. Confirms a note before writing it. Does not run the block 2 evals.
run: install
	$(PY) main.py agent

# The agent task set. CALLS THE PAID MODEL with the cache off. Not part of make check. Use agent-eval-dry to check the file for free.
agent-eval: install
	$(PY) main.py agent-eval

agent-eval-dry:
	$(PY) main.py agent-eval --dry-run

# ---- Block 4: the API ----

# Fetch + ingest only when the corpus is missing (the docs text is not in git; fetching needs Chrome for the PDFs).
corpus: install
	test -f data/processed/chunks_structure.jsonl || ($(PY) main.py fetch && $(PY) main.py ingest)

# ONE COMMAND: corpus on the host, then the API and Redis in containers. Needs .env (see .env.example).
up: corpus
	test -f .env || (echo "Create .env first: cp .env.example .env, then fill it in" && exit 1)
	docker compose up --build

down:
	docker compose down

# Without Docker: needs a Redis at $$REDIS_URL (brew install redis && redis-server).
serve: corpus
	$(PY) -m uvicorn api.main:app_factory --factory --port 8000

# Attack + normal-request cases through the real pipeline with a scripted (hijacked) model. Offline, free.
security-eval:
	TOKENIZER=approx $(PY) -m evals.security.run

# PAID (about $0.08): latency and cost against the running stack. Restart the API first so the cold request is really cold:
#   RATE_LIMIT_PER_MINUTE=600 docker compose up -d && docker compose restart api
bench:
	$(PY) -m bench.run --url http://localhost:8000 --label $${LABEL:-run} --rounds 3

# Free: the same code path on an in-process fake model.
bench-dry:
	TOKENIZER=approx $(PY) -m bench.run --dry --rounds 2 --limit 6 --label dry
