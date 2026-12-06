PY := ./venv/bin/python

.PHONY: test check run dry-run schedule retry init-db smoke profile feeds

test:
	$(PY) -m unittest discover -s tests -t . -v

check:
	$(PY) -m jobfinder check

run:
	$(PY) -m jobfinder run

dry-run:
	DRY_RUN=true $(PY) -m jobfinder run

schedule:
	$(PY) -m jobfinder schedule

retry:
	$(PY) -m jobfinder retry

init-db:
	$(PY) -m jobfinder init-db

feeds:
	$(PY) -m jobfinder feeds

profile:
	$(PY) -m jobfinder profile

smoke:
	$(PY) -m jobfinder smoke-ollama
	$(PY) -m jobfinder smoke-notion
