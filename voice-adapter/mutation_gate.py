"""Mutation gate (Stryker-style, stdlib only): break the module one way at a time and require its tests to notice.

    python mutation_gate.py tv_intent.py test_tv_intent.py

Each mutant changes one thing: a comparison, `and`/`or`, a `not`, a number (+1), a string (to ""), a mapping entry
(dropped, or its value swapped with the next one), a return value (to None) or an if/else. The mutant replaces the
module in a scratch dir next to a copy of the test file; `python -m unittest <test>` must fail there (the mutant is
"killed"). Any surviving mutant fails the gate: a broken intent mapping must fail CI. A line ending in `# nomut` is
skipped (equivalent mutants only, reason after it: `# nomut: <why>`). Exit 0 = every mutant killed.
"""
from __future__ import annotations

import argparse
import ast
import copy
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SWAP_CMP = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.GtE, ast.GtE: ast.Lt, ast.Gt: ast.LtE, ast.LtE: ast.Gt,
            ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is}
SWAP_BIN = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.BitOr: ast.BitAnd, ast.BitAnd: ast.BitOr}


def _skipped_ids(tree: ast.AST) -> set[int]:
    """Docstrings, and every node inside a type annotation (never evaluated under `from __future__ import
    annotations`, so mutating one is always an equivalent mutant)."""
    ids = set()
    for node in ast.walk(tree):
        notes = [getattr(node, "returns", None), getattr(node, "annotation", None)]
        for note in filter(None, notes):
            ids.update(id(n) for n in ast.walk(note))
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            ids.add(id(body[0].value))
    return ids


def mutation_points(tree: ast.AST, skip_lines: set[int]):
    """Yield (path, kind, lineno, description): path locates the node by walk order in a fresh copy of the tree."""
    skipped = _skipped_ids(tree)
    for i, node in enumerate(ast.walk(tree)):
        line = getattr(node, "lineno", 0)
        if line in skip_lines or id(node) in skipped:
            continue
        if isinstance(node, ast.Compare):
            for j, op in enumerate(node.ops):
                if type(op) in SWAP_CMP:
                    yield i, ("cmp", j), line, f"{type(op).__name__} -> {SWAP_CMP[type(op)].__name__}"
        elif isinstance(node, ast.BoolOp):
            yield i, ("bool",), line, f"{type(node.op).__name__} -> {'Or' if isinstance(node.op, ast.And) else 'And'}"
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            yield i, ("not",), line, "drop not"
        elif isinstance(node, ast.BinOp) and type(node.op) in SWAP_BIN:
            yield i, ("bin",), line, f"{type(node.op).__name__} -> {SWAP_BIN[type(node.op)].__name__}"
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, bool):
                yield i, ("const", not node.value), line, f"{node.value} -> {not node.value}"
            elif isinstance(node.value, int):
                yield i, ("const", node.value + 1), line, f"{node.value} -> {node.value + 1}"
            elif isinstance(node.value, str) and node.value:
                yield i, ("const", ""), line, f"{node.value[:40]!r} -> ''"
        elif isinstance(node, ast.Dict):
            for j in range(len(node.keys)):
                key = ast.unparse(node.keys[j]) if node.keys[j] is not None else "**"
                yield i, ("dict-drop", j), line, f"drop {key[:30]}"
                nxt = node.values[(j + 1) % len(node.values)]
                if len(node.keys) > 1 and ast.dump(nxt) != ast.dump(node.values[j]):  # equal values: no change
                    yield i, ("dict-swap", j), line, f"swap value of {key[:30]} with the next"
        elif isinstance(node, ast.Return) and node.value is not None and not (
                isinstance(node.value, ast.Constant) and node.value.value is None):
            yield i, ("return",), line, "return None"
        elif isinstance(node, ast.IfExp):
            yield i, ("ifexp",), line, "swap if/else"
        elif isinstance(node, ast.If):
            yield i, ("if",), line, "negate if"


def mutate(tree: ast.AST, index: int, how: tuple) -> str:
    tree = copy.deepcopy(tree)
    node = next(n for k, n in enumerate(ast.walk(tree)) if k == index)
    kind = how[0]
    if kind == "cmp":
        node.ops[how[1]] = SWAP_CMP[type(node.ops[how[1]])]()
    elif kind == "bool":
        node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
    elif kind == "not":
        node.op = ast.UAdd()  # +x: truthiness of x itself, so `not` is gone
        node.operand = ast.Call(ast.Name("bool", ast.Load()), [node.operand], [])
    elif kind == "bin":
        node.op = SWAP_BIN[type(node.op)]()
    elif kind == "const":
        node.value = how[1]
    elif kind == "dict-drop":
        del node.keys[how[1]], node.values[how[1]]
    elif kind == "dict-swap":
        j, k = how[1], (how[1] + 1) % len(node.values)
        node.values[j], node.values[k] = node.values[k], node.values[j]
    elif kind == "return":
        node.value = ast.Constant(None)
    elif kind == "ifexp":
        node.body, node.orelse = node.orelse, node.body
    elif kind == "if":
        node.test = ast.UnaryOp(ast.Not(), node.test)
    return ast.unparse(ast.fix_missing_locations(tree))


def run_tests(workdir: Path, test_module: str, timeout: float) -> bool:
    """True when the tests pass (the mutant survived)."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        done = subprocess.run([sys.executable, "-m", "unittest", "-q", test_module], cwd=workdir, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False  # a hang is a detected change
    return done.returncode == 0


def gate(target: Path, test: Path, *, jobs: int = 0, timeout: float = 30.0, out=sys.stdout) -> int:
    source = target.read_text()
    tree = ast.parse(source)
    skip = {n for n, text in enumerate(source.splitlines(), 1) if "# nomut" in text}
    points = list(mutation_points(tree, skip))
    root = Path(tempfile.mkdtemp(prefix="mutation-gate-"))
    try:
        base = root / "base"
        base.mkdir()
        shutil.copy(target, base / target.name)
        shutil.copy(test, base / test.name)
        if not run_tests(base, test.stem, timeout):
            print(f"mutation gate: {test.name} fails on the unmutated {target.name}; fix the tests first", file=out)
            return 2

        def one(n_point):
            n, (index, how, line, desc) = n_point
            work = root / f"m{n}"
            work.mkdir()
            (work / target.name).write_text(mutate(tree, index, how))
            shutil.copy(test, work / test.name)
            return line, desc, run_tests(work, test.stem, timeout)

        with ThreadPoolExecutor(max_workers=jobs or min(8, os.cpu_count() or 2)) as pool:
            results = list(pool.map(one, enumerate(points)))
    finally:
        shutil.rmtree(root, ignore_errors=True)
    survivors = [(line, desc) for line, desc, survived in results if survived]
    killed = len(results) - len(survivors)
    for line, desc in sorted(survivors):
        print(f"SURVIVED {target.name}:{line}: {desc}", file=out)
    score = 100.0 * killed / len(results) if results else 100.0
    print(f"mutation gate: {killed}/{len(results)} mutants killed ({score:.1f}%), {len(survivors)} survived", file=out)
    return 1 if survivors else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("target", type=Path)
    ap.add_argument("test", type=Path)
    ap.add_argument("--jobs", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=30.0)
    args = ap.parse_args(argv)
    return gate(args.target, args.test, jobs=args.jobs, timeout=args.timeout)


if __name__ == "__main__":
    sys.exit(main())
