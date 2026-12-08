PY ?= .venv/bin/python

.PHONY: all install fetch ingest index eval-retrieval eval check grade calibrate test run agent-eval agent-eval-dry

# One command from a fresh clone: download docs, ingest, compare retrieval, run answer evals.
all: install fetch ingest eval-retrieval eval

install:
	test -d .venv || python3.12 -m venv .venv
	$(PY) -m pip install -q -r requirements.txt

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
	$(PY) -m unittest discover -s tests -t . -v

# One question on the keyboard. Confirms a note before writing it. Does not run the block 2 evals.
run: install
	$(PY) main.py agent

# The agent task set. CALLS THE PAID MODEL with the cache off. Not part of make check. Use agent-eval-dry to check the file for free.
agent-eval: install
	$(PY) main.py agent-eval

agent-eval-dry:
	$(PY) main.py agent-eval --dry-run
