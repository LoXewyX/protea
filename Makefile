PYTHON ?= python3

.PHONY: test check-examples bench-pools clean

test:
	python -m unittest discover -s tests -v

check-examples:
	@# The concurrency examples need the mmap-backed runtime, so check them all with --heap.
	@set -e; for source in examples/*.p; do $(PYTHON) proteac.py "$$source" --check --heap; done

bench-pools:
	@# Fails when per-thread shards lose their speedup or the shared lock regresses.
	$(PYTHON) benchmarks/heapless_pool/run_benchmark.py --check

clean:
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -f *.o *.asm a.out
