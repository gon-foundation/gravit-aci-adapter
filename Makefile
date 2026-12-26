SAFR_COMMIT := 3bd8b726840ea1efcebde52fc4dec105445ceb5d
VERIFIER_TAG := v0.12.0
PYTHON ?= python3
PY := PYTHONPATH=.:.deps/safr .venv/bin/python

setup:
	$(PYTHON) -m venv .venv
	[ -d .deps/verifier ] || git -c advice.detachedHead=false clone -q --depth 1 --branch $(VERIFIER_TAG) https://github.com/gon-foundation/verifier.git .deps/verifier
	[ -d .deps/safr ] || (git clone -q https://github.com/gon-foundation/gravit-safr-adapter.git .deps/safr && git -C .deps/safr -c advice.detachedHead=false checkout -q $(SAFR_COMMIT))
	.venv/bin/python -m pip install -q -e .deps/verifier pytest "mcp==2.4.1"

run:
	$(PY) -m scenarios.run

check:
	$(PY) -m scenarios.check

test:
	$(PY) -m pytest -q tests

.PHONY: setup check run test
