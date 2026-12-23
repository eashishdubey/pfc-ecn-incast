PY ?= python3
.PHONY: test results
test:
	$(PY) -m unittest discover -s tests -t . -v
results:
	$(PY) experiments/run_all.py
