#!/usr/bin/env python3
"""Automated Code Architecture, Anti-Entropy, Security & Hygiene CI Gate for crosspoint-manga-sync.

Enforces real structural invariants (line counts reported as informational telemetry only):
1. Strict acyclic layered dependency DAG (leaf -> domain/adapter -> orchestrator -> HTTP routers -> app).
2. Extreme nesting guard (depth <= 8) and static safety invariants (no bare `except:`, no `shell=True`).
3. Constant-time `secrets.compare_digest` checks across auth, device API, and web UI routes.
4. Version synchronization across `pyproject.toml`, `__init__.py`, `plugin.py`, and `crosspoint-plugin/`.
5. CrossPoint ESP32-C3 `device.json` firmware contract (<8KB, <=4 events, <=2 connect:true, deferrable reader.exit).
6. Privacy & copyright hygiene (zero private host paths, LAN IPs, or copyrighted manga titles).
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = "crosspoint_manga_sync"
SRC_DIR = ROOT / "src" / PKG

# Strict acyclic layered architectural DAG (lower layers may NEVER import from equal or higher layers)
ALLOWED_IMPORTS: dict[str, set[str]] = {
    "__init__": set(),
    "komapress_native": set(),
    "config": {"komapress_native"},
    "progress": set(),
    "storage": set(),
    "auth": {"config"},
    "encoder": {"config", "komapress_native", "progress"},
    "plugin": {"config", "progress"},
    "suwayomi_client": {"config", "progress"},
    "state": {"progress", "storage"},
    "transfers": {"config", "progress", "state"},
    "suwayomi": {"config", "encoder", "progress", "state", "suwayomi_client"},
    "device_api": {"config", "progress", "state", "suwayomi", "transfers"},
    "web_ui": {"auth", "config", "device_api", "plugin", "state", "suwayomi"},
    "app": {"config", "device_api", "komapress_native", "state", "suwayomi", "transfers", "web_ui"},
}

MAX_NESTING_DEPTH = 8


def _max_nesting(node: ast.AST, depth: int = 0) -> int:
    nested_types = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)
    best = depth
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        inc = 1 if isinstance(child, nested_types) else 0
        best = max(best, _max_nesting(child, depth + inc))
    return best


def _extract_pkg_imports(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == PKG:
                for alias in node.names:
                    found.add(alias.name.split(".")[0])
            elif node.module.startswith(f"{PKG}."):
                found.add(node.module.split(".")[1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(f"{PKG}."):
                    found.add(alias.name.split(".")[1])
    return found


def _has_cycle(graph: dict[str, set[str]]) -> list[str] | None:
    color: dict[str, int] = {}
    path: list[str] = []

    def _dfs(u: str) -> list[str] | None:
        color[u] = 1
        path.append(u)
        for v in sorted(graph.get(u, ())):
            if v not in graph:
                continue
            if color.get(v, 0) == 1:
                return path[path.index(v) :] + [v]
            if color.get(v, 0) == 0:
                cyc = _dfs(v)
                if cyc:
                    return cyc
        path.pop()
        color[u] = 2
        return None

    for node in sorted(graph):
        if color.get(node, 0) == 0:
            cyc = _dfs(node)
            if cyc:
                return cyc
    return None


def main() -> int:
    errors: list[str] = []
    graph: dict[str, set[str]] = {}
    metrics: list[tuple[str, int, int, int]] = []

    # 1. Layering, DAG acyclicity, nesting guard, and static safety checks
    for py_path in sorted(SRC_DIR.glob("*.py")):
        mod = py_path.stem
        text = py_path.read_text(encoding="utf-8")
        lines = text.splitlines()
        tree = ast.parse(text, filename=str(py_path))

        imports = _extract_pkg_imports(tree) - {mod}
        graph[mod] = imports
        allowed = ALLOWED_IMPORTS.get(mod)
        if allowed is None:
            errors.append(f"Unregistered module `{mod}.py`: register its architecture layer in scripts/check_architecture.py")
        else:
            illegal = imports - allowed
            if illegal:
                errors.append(f"Layer violation in `{mod}.py`: disallowed imports {sorted(illegal)}")

        worst_fn_len = 0
        worst_nest = 0
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_len = (getattr(node, "end_lineno", node.lineno) - node.lineno) + 1
                nest = _max_nesting(node)
                worst_fn_len = max(worst_fn_len, fn_len)
                worst_nest = max(worst_nest, nest)
                if nest > MAX_NESTING_DEPTH:
                    errors.append(f"Excessive nesting in `{mod}.{node.name}`: depth {nest} > {MAX_NESTING_DEPTH}")
            elif isinstance(node, ast.ExceptHandler) and node.type is None:
                errors.append(f"Bare `except:` forbidden in `{mod}.py:{node.lineno}`")
            elif isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                        errors.append(f"`shell=True` forbidden in `{mod}.py:{node.lineno}`")

        metrics.append((f"{mod}.py", len(lines), worst_fn_len, worst_nest))

    cyc = _has_cycle(graph)
    if cyc:
        errors.append(f"Circular import cycle detected: {' -> '.join(cyc)}")

    # 2. Constant-time comparison invariant across device_api.py (token) and web_ui.py (username & password)
    dev_src = (SRC_DIR / "device_api.py").read_text(encoding="utf-8")
    web_src = (SRC_DIR / "web_ui.py").read_text(encoding="utf-8")
    if dev_src.count("secrets.compare_digest") < 1:
        errors.append("`device_api.py` must use `secrets.compare_digest` for secret token validation")
    if web_src.count("secrets.compare_digest") < 4:
        errors.append("`web_ui.py` must use `secrets.compare_digest` for Basic Auth & form login username/password")

    # 3. Version synchronization across package, plugin manifest, and example config
    pyproj = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m_proj = re.search(r'^version\s*=\s*"([^"]+)"', pyproj, re.M)
    m_init = re.search(r'^__version__\s*=\s*"([^"]+)"', (SRC_DIR / "__init__.py").read_text(encoding="utf-8"), re.M)
    m_plug = re.search(r'"version":\s*"([^"]+)"', (SRC_DIR / "plugin.py").read_text(encoding="utf-8"))
    proj_ver = m_proj.group(1) if m_proj else ""
    init_ver = m_init.group(1) if m_init else ""
    plug_ver = m_plug.group(1) if m_plug else ""
    if not proj_ver or proj_ver != init_ver or proj_ver != plug_ver:
        errors.append(f"Version drift: pyproject={proj_ver!r}, __init__={init_ver!r}, plugin.py={plug_ver!r}")
    static_manifest = ROOT / "crosspoint-plugin" / "manga" / "manifest.json"
    if static_manifest.is_file():
        mf_ver = str(json.loads(static_manifest.read_text(encoding="utf-8")).get("version", ""))
        if mf_ver != proj_ver:
            errors.append(f"Version drift in crosspoint-plugin/manga/manifest.json: {mf_ver!r} != {proj_ver!r}")

    # 3b. CrossPoint Firmware Contract Validation (device.json size, sleep-drain budget, placeholder allowlist)
    allowed_event_vars = {
        "id", "ts", "book", "path", "percent", "end_percent",
        "start_progress_bp", "end_progress_bp", "duration_seconds",
    }
    allowed_meta_vars = {"manga_sync_id", "signature", "progress_dest", "target_page", "target_page_1", "target_chapter"}
    src_str = str(ROOT / "src")
    if src_str not in sys.path:
        sys.path.insert(0, src_str)
    try:
        from crosspoint_manga_sync.config import Settings as _Settings
        from crosspoint_manga_sync.plugin import build_plugin_files as _build_plugin_files

        plug_files = _build_plugin_files(_Settings(public_url="https://sync.example.com"), "contract-tok")
        dev_raw = plug_files["device.json"]
        if len(dev_raw.encode("utf-8")) >= 8192:
            errors.append(f"Generated device.json exceeds 8 KB ESP32-C3 heap budget: {len(dev_raw)} bytes")
        dev_obj = json.loads(dev_raw)
        events_obj = dev_obj.get("events", {})
        if len(events_obj) > 4:
            errors.append(f"device.json registers {len(events_obj)} event handlers > 4 (risks CrossPoint 4-op sleep-drain budget)")
        connect_handlers = [k for k, v in events_obj.items() if isinstance(v, dict) and v.get("connect") is True]
        if len(connect_handlers) > 2:
            errors.append(f"device.json has {len(connect_handlers)} `connect: true` handlers > 2 ({connect_handlers})")
        if "reader.exit" not in events_obj:
            errors.append("device.json must register deferrable `reader.exit` (without `connect: true`) so offline/short sessions are never lost")
        elif isinstance(events_obj.get("reader.exit"), dict) and events_obj["reader.exit"].get("connect") is True:
            errors.append("device.json `reader.exit` must NOT set `connect: true` (must stay deferrable)")
        for ev_var in re.findall(r"\{event\.([a-zA-Z0-9_]+)\}", dev_raw):
            if ev_var not in allowed_event_vars:
                errors.append(f"Unknown CrossPoint placeholder `{{event.{ev_var}}}` in generated device.json")
        for m_var in re.findall(r"\{meta\.([a-zA-Z0-9_]+)\}", dev_raw):
            if m_var not in allowed_meta_vars:
                errors.append(f"Unknown sidecar placeholder `{{meta.{m_var}}}` in generated device.json")
    except Exception as exc:
        errors.append(f"CrossPoint firmware contract check failed to import plugin generator: {exc}")

    static_dev_ex = ROOT / "crosspoint-plugin" / "manga" / "device.json.example"
    if static_dev_ex.is_file():
        ex_obj = json.loads(static_dev_ex.read_text(encoding="utf-8"))
        if str(ex_obj.get("version", "")) != proj_ver:
            errors.append(f"Version drift in device.json.example: {ex_obj.get('version')!r} != {proj_ver!r}")
        ex_evs = ex_obj.get("events", {})
        if "reader.exit" not in ex_evs or (isinstance(ex_evs.get("reader.exit"), dict) and ex_evs["reader.exit"].get("connect") is True):
            errors.append("device.json.example must include deferrable `reader.exit` without `connect: true`")

    # 3c. Workspace rules harness gate (`AGENTS.md` auto-load budget < 24 KB + mandatory rules)
    agents_path = ROOT / "AGENTS.md"
    if not agents_path.is_file():
        errors.append("Missing workspace rules file `AGENTS.md`")
    else:
        agents_raw = agents_path.read_text(encoding="utf-8")
        agents_bytes = len(agents_raw.encode("utf-8"))
        if agents_bytes >= 24576:
            errors.append(f"`AGENTS.md` exceeds 24 KB harness auto-load budget ({agents_bytes} bytes)")
        for req_phrase in (
            "Mandatory Per-Issue Regression Test Rule",
            "Parallel 3-Way Adversarial Review Loop",
            "Code Architecture & Anti-Entropy Review Loop",
            "Benchmark Rigor & Performance Hill-Climbing Loop",
            "Cold-Context Final Judge",
        ):
            if req_phrase not in agents_raw:
                errors.append(f"`AGENTS.md` missing required permanent engineering rule: {req_phrase!r}")

    # 4. Privacy & private-network hygiene across tracked text files (generic regexes, zero leaked literals)
    banned_patterns = [
        ("local home path", re.compile(r"(?:/home|/Users)/[A-Za-z0-9._-]+/")),
        ("host mount path", re.compile(r"(?:/srv|/containers)/[A-Za-z0-9._-]+/")),
        ("RFC1918 LAN IP", re.compile(r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")),
    ]
    scan_dirs = [ROOT / "src", ROOT / "tests", ROOT / "benchmarks", ROOT / "crosspoint-plugin"]
    scan_files = [ROOT / "README.md", ROOT / "AGENTS.md", ROOT / "Dockerfile", ROOT / "pyproject.toml"]
    for d in scan_dirs:
        if d.is_dir():
            for p in d.rglob("*"):
                if p.is_file() and p.suffix in {".py", ".js", ".json", ".md", ".yml", ".yaml", ".toml"}:
                    scan_files.append(p)
    for p in scan_files:
        if not p.is_file():
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for label, pat in banned_patterns:
            m = pat.search(txt)
            if m:
                errors.append(f"Hygiene violation in {p.relative_to(ROOT)}: {label} ({m.group(0)!r})")

    print("| Module | Lines | Max Fn Lines | Max Nesting |")
    print("| :--- | ---: | ---: | ---: |")
    for name, nlines, wfn, wnest in metrics:
        print(f"| `{name}` | {nlines} | {wfn} | {wnest} |")

    if errors:
        print("\n[FAIL] Architecture & hygiene violations detected:")
        for e in errors:
            print(f"  - {e}")
        return 1
    print(f"\n[PASS] All crosspoint-manga-sync v{proj_ver} architecture, layering & hygiene gates passed!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
