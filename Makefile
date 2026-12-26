SAFR_COMMIT := d8817352293d62a347046863c55f9c90431633c4
VERIFIER_TAG := v0.12.0
PYTHON ?= python3
# One directory per version, so that a changed pin is never served by an older copy.
SAFR := .deps/safr-$(SAFR_COMMIT)
VERIFIER := .deps/verifier-$(VERIFIER_TAG)
PY := PYTHONPATH=.:$(SAFR) .venv/bin/python

setup:
	$(PYTHON) -m venv .venv
	[ -d $(VERIFIER) ] || git -c advice.detachedHead=false clone -q --depth 1 --branch $(VERIFIER_TAG) https://github.com/gon-foundation/verifier.git $(VERIFIER)
	[ -d $(SAFR) ] || (rm -rf $(SAFR).part && git clone -q https://github.com/gon-foundation/gravit-safr-adapter.git $(SAFR).part && git -C $(SAFR).part -c advice.detachedHead=false checkout -q $(SAFR_COMMIT) && mv $(SAFR).part $(SAFR))
	.venv/bin/python -m pip install -q -e $(VERIFIER) pytest "mcp==2.4.1"

run:
	$(PY) -m scenarios.run

check:
	$(PY) -m scenarios.check

# Read only: compares ACI's MCP server with the adapter's assumptions. Needs ACI_ENTITY_ID and ACI_TOKEN.
probe:
	$(PY) -m gravit_aci.probe $(URL)

test:
	$(PY) -m pytest -q tests

.PHONY: setup check probe run test
