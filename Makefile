PYTHON ?= python3

.PHONY: test check-examples clean

test:
	python -m unittest discover -s tests -v

check-examples:
	@set -e; for source in examples/*.p; do $(PYTHON) proteac.py "$$source" --check; done

clean:
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -f *.o *.asm a.out
