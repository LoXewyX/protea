# Prefer the project virtualenv when it exists; CI installs into system python.
PYTHON ?= $(shell if [ -x .venv/bin/python ]; then echo .venv/bin/python; else echo python3; fi)

.PHONY: test test-unittest check-examples bench-pools accel accel-clean clean

# pytest-xdist runs independent tests concurrently; `make test-unittest` keeps
# the serial stdlib-unittest path available.
test:
	$(PYTHON) -m pytest tests -q

test-unittest:
	$(PYTHON) -m unittest discover -s tests -v

check-examples:
	@set -e; for source in examples/*.p; do $(PYTHON) proteac.py "$$source" --check; done

bench-pools:
	@# Fails when per-thread shards lose their speedup or the shared lock regresses.
	$(PYTHON) benchmarks/heapless_pool/run_benchmark.py --check

# Build the optional Rust accelerator (lexer, literal decoding, optimizer
# helpers) and install it where `import protea_accel` finds it. The compiler
# falls back to pure Python when this module is absent.
accel:
	cd rust/protea_accel && cargo build --release
	cp rust/protea_accel/target/release/libprotea_accel$(shell $(PYTHON) -c "import sysconfig; print(sysconfig.get_config_var('SHLIB_SUFFIX') or '.so')") protea_accel$(shell $(PYTHON) -c "import sysconfig; print(sysconfig.get_config_var('SHLIB_SUFFIX') or '.so')")

accel-clean:
	cd rust/protea_accel && cargo clean
	rm -f protea_accel.so protea_accel.dylib

clean:
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -f *.o *.asm a.out
