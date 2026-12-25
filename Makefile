PYTHON ?= python3

.PHONY: test lint arch formal bench plugin-check build ci clean

test:
	PYTHONPATH=src pytest -v

lint:
	ruff check src tests benchmarks scripts

arch:
	$(PYTHON) scripts/check_architecture.py

formal:
	lean formal/ProgressModel.lean
	@if [ -n "$$TLA2TOOLS_JAR" ] && [ -f "$$TLA2TOOLS_JAR" ]; then \
		java -XX:+UseParallelGC -cp "$$TLA2TOOLS_JAR" tlc2.TLC -metadir /tmp/tlc_states -workers auto -config formal/MangaSync.cfg formal/MangaSync.tla; \
	else \
		echo "Set TLA2TOOLS_JAR=/path/to/tla2tools.jar to run TLC model checking"; \
	fi

bench:
	PYTHONPATH=src $(PYTHON) benchmarks/bench_ci.py --check

plugin-check:
	PYTHONPATH=src $(PYTHON) -c '\
	import io, json, tempfile, subprocess, zipfile; \
	from crosspoint_manga_sync.config import Settings; \
	from crosspoint_manga_sync.plugin import build_plugin_zip; \
	zf = zipfile.ZipFile(io.BytesIO(build_plugin_zip(Settings(public_url="https://sync.example.com"), "tok123"))); \
	mf = json.loads(zf.read("manga/manifest.json")); \
	dev = json.loads(zf.read("manga/device.json")); \
	assert mf.get("title") == "Manga Sync" and mf.get("version") and mf.get("version") == dev.get("version"); \
	assert "browse" in dev and "events" in dev and "download" in dev; \
	tf = tempfile.NamedTemporaryFile(suffix=".js", delete=False); \
	tf.write(zf.read("manga/plugin.js")); tf.close(); \
	subprocess.run(["node", "--check", tf.name], check=True); \
	import os; os.unlink(tf.name); \
	print("[PASS] CrossPoint plugin manifest, device.json, and plugin.js syntax verified!")'

build:
	rm -rf build dist src/*.egg-info
	$(PYTHON) -m build

ci: lint arch test plugin-check bench

clean:
	rm -rf build dist *.egg-info src/*.egg-info .pytest_cache .ruff_cache
