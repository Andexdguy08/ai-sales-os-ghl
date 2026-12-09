PY := $(shell [ -x .venv/bin/python ] && echo .venv/bin/python || echo python3)
PORT ?= 8091

.PHONY: demo run seed test venv
venv:            ## create the virtualenv (system site packages + pytest)
	python3 -m venv --system-site-packages .venv && .venv/bin/pip install -q pytest
demo:            ## reset to the deterministic seed and start the app on http://127.0.0.1:$(PORT)
	PORT=$(PORT) ./run.sh --reset
run:             ## start the app, keeping the current data
	PORT=$(PORT) ./run.sh
seed:            ## reset the database to the deterministic seed
	$(PY) -m app.seed
test:            ## run the test suite (always mock/simulated; never touches a real API)
	$(PY) -m pytest -q
