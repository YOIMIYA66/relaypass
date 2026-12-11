from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

MAX_FILE_LINES = 600
MAX_FUNCTION_LINES = 120
FILE_RATCHET = {
    "relaypass/adapters/agy.py": 610,
    "relaypass/policy.py": 820,
    "relaypass/runner.py": 1187,
}
FUNCTION_RATCHET = {
    "relaypass/adapters/agy.py:parse_agy_output": 134,
    "relaypass/adapters/agy.py:run_round": 134,
    "relaypass/adapters/qoder.py:run_round": 175,
    "relaypass/cli.py:main": 206,
    "relaypass/runner.py:reply_job": 162,
    "relaypass/runner.py:review_job": 179,
    "relaypass/runner.py:run_cycle": 194,
    "relaypass/runner.py:start_job": 230,
}


def effective_lines(lines: list[str]) -> int:
    return sum(bool(line.strip()) and not line.lstrip().startswith("#") for line in lines)


def module_name(path: Path, root: Path) -> str:
    relative = path.relative_to(root).with_suffix("")
    parts = list(relative.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def imported_modules(tree: ast.AST, module: str, is_package: bool) -> set[str]:
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names if alias.name.startswith("relaypass"))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                package = module.split(".") if is_package else module.split(".")[:-1]
                base = package[: len(package) - node.level + 1]
                if node.module:
                    base.extend(node.module.split("."))
                prefix = ".".join(base)
                if node.module:
                    imports.add(prefix)
                else:
                    imports.update(f"{prefix}.{alias.name}" for alias in node.names)
            elif node.module and node.module.startswith("relaypass"):
                imports.add(node.module)
    return imports


def find_cycle(graph: dict[str, set[str]]) -> list[str] | None:
    visiting: set[str] = set()
    visited: set[str] = set()
    stack: list[str] = []

    def visit(module: str) -> list[str] | None:
        if module in visiting:
            return stack[stack.index(module) :] + [module]
        if module in visited:
            return None
        visiting.add(module)
        stack.append(module)
        for dependency in sorted(graph.get(module, ())):
            if dependency in graph:
                cycle = visit(dependency)
                if cycle:
                    return cycle
        stack.pop()
        visiting.remove(module)
        visited.add(module)
        return None

    for module in sorted(graph):
        cycle = visit(module)
        if cycle:
            return cycle
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Check internal imports and Python size limits")
    parser.add_argument("--strict", action="store_true", help="Ignore grandfathered size baselines")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    package = repo / "relaypass"
    paths = sorted(package.rglob("*.py"))
    modules = {module_name(path, repo): path for path in paths}
    graph: dict[str, set[str]] = {}
    failures: list[str] = []

    for module, path in modules.items():
        relative = path.relative_to(repo).as_posix()
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        graph[module] = imported_modules(tree, module, path.name == "__init__.py")
        lines = source.splitlines()
        count = effective_lines(lines)
        file_limit = MAX_FILE_LINES if args.strict else FILE_RATCHET.get(relative, MAX_FILE_LINES)
        if count > file_limit:
            failures.append(f"{relative}: {count} effective lines exceeds {file_limit}")
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            function_lines = lines[node.lineno - 1 : node.end_lineno]
            count = effective_lines(function_lines)
            key = f"{relative}:{node.name}"
            limit = MAX_FUNCTION_LINES if args.strict else FUNCTION_RATCHET.get(key, MAX_FUNCTION_LINES)
            if count > limit:
                failures.append(f"{key}: {count} effective lines exceeds {limit}")

    cycle = find_cycle(graph)
    if cycle:
        failures.append("circular internal import: " + " -> ".join(cycle))
    for failure in failures:
        print(failure, file=sys.stderr)
    if failures:
        return 1
    print(f"check_limits: OK ({len(paths)} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
