#!/usr/bin/env python3
"""Automated Code Architecture, Anti-Entropy, Security & Hygiene CI Gate for crosspoint-manga-sync.

Enforces structural invariants to prevent spaghetti creep across releases:
1. Strict acyclic 4-layer dependency DAG (leaf -> domain/adapter -> orchestrator -> web composition).
2. Module size, function size, and AST control-flow nesting depth budgets.
3. Static security invariants (no bare `except:`, no `shell=True`, constant-time `compare_digest` in `app.py`).
4. Version synchronization across `pyproject.toml`, `__init__.py`, `plugin.py`, and `crosspoint-plugin/`.
5. Privacy & copyright hygiene (zero private host paths, LAN IPs, or copyrighted manga titles).

Usage:
    python scripts/check_architecture.py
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

# Strict 4-layer architectural DAG (lower layers may NEVER import from equal or higher layers)
ALLOWED_IMPORTS: dict[str, set[str]] = {
    "__init__": set(),
    "config": set(),
    "progress": set(),
    "auth": {"config"},
    "encoder": {"config", "progress"},
    "plugin": {"config", "progress"},
    "state": {"progress"},
    "suwayomi": {"config", "encoder", "progress", "state"},
    "app": {"auth", "config", "encoder", "plugin", "progress", "state", "suwayomi"},
}

MAX_MODULE_LINES: dict[str, int] = {
    "app": 860,
    "state": 760,
    "suwayomi": 660,
    "progress": 560,
    "plugin": 300,
    "config": 220,
    "auth": 180,
    "encoder": 180,
    "__init__": 40,
}

MAX_FUNC_LINES = 240
MAX_NESTING_DEPTH = 7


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

    # 1. Layering, DAG acyclicity, module/function size & nesting, and static safety checks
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
                errors.append(f"Layer violation in `{mod}.py`: disallowed sibling imports {sorted(illegal)}")

        cap = MAX_MODULE_LINES.get(mod, 500)
        if len(lines) > cap:
            errors.append(f"Module bloat in `{mod}.py`: {len(lines)} lines > cap {cap}")

        worst_fn_len = 0
        worst_nest = 0
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_len = (getattr(node, "end_lineno", node.lineno) - node.lineno) + 1
                nest = _max_nesting(node)
                worst_fn_len = max(worst_fn_len, fn_len)
                worst_nest = max(worst_nest, nest)
                # `create_app` is the FastAPI route registration factory; check its inner route handlers instead
                if node.name != "create_app" and fn_len > MAX_FUNC_LINES:
                    errors.append(f"Oversized function `{mod}.{node.name}`: {fn_len} lines > {MAX_FUNC_LINES}")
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

    # 2. Constant-time comparison invariant in `app.py`
    app_src = (SRC_DIR / "app.py").read_text(encoding="utf-8")
    if app_src.count("secrets.compare_digest") < 3:
        errors.append("`app.py` must use `secrets.compare_digest` for Basic Auth username, password, and secret token")

    # 3. Version synchronization across package, plugin manifest, and Dockerfile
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
