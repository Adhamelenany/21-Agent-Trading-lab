#!/usr/bin/env python3
"""Test-quality lint (v1.5.2-RC-03.2, spec P1-06 item 6 / T29-T31).

A STRICT AST-based checker for the test tree - a simple text search is
NOT enough, because a vacuous comparison can hide inside a multi-line
expression inside parentheses. This module walks every AST `assert`
statement and flags:

- or_true_assert:  the asserted expression contains a BoolOp(Or) whose
  operands include the constant True  ->  `assert x or True`,
  including the multi-line parenthesised form.
- bare_assert_true: `assert True` (with or without a message).

Exit code 1 when any finding exists (CI gate). Usage:
    python scripts/test_quality_lint.py [paths...]   # default: backend/tests
"""
import ast
import os
import sys

FINDING_KINDS = ("or_true_assert", "bare_assert_true")


def _is_const_true(node):
    return isinstance(node, ast.Constant) and node.value is True


def _contains_or_true(node):
    """True when the expression subtree contains BoolOp(Or) with a
    True constant operand (the vacuous-assertion pattern, any depth)."""
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        if any(_is_const_true(v) for v in node.values):
            return True
        # `or True` nested deeper, e.g. ((x or y) or True)
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.BoolOp) and isinstance(child.op, ast.Or) \
                and any(_is_const_true(v) for v in child.values):
            return True
        if _contains_or_true(child):
            return True
    return False


def lint_file(path):
    """Lint one file; returns a list of findings
    ({kind, file, line, snippet})."""
    with open(path, "rb") as f:
        src = f.read()
    try:
        tree = ast.parse(src, filename=path)
    except SyntaxError as exc:
        return [{"kind": "syntax_error", "file": path,
                 "line": exc.lineno or 0, "snippet": str(exc)[:120]}]
    findings = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assert):
            continue
        test = node.test
        # strip a leading parenthesised expression - ast already did
        if _is_const_true(test):
            findings.append({"kind": "bare_assert_true", "file": path,
                             "line": node.lineno,
                             "snippet": "assert True"})
            continue
        if _contains_or_true(test):
            line = src.splitlines()[node.lineno - 1] \
                if node.lineno <= len(src.splitlines()) else ""
            findings.append({"kind": "or_true_assert", "file": path,
                             "line": node.lineno,
                             "snippet": line.strip()[:120]})
    return findings


def lint_tree(path):
    """Lint a file or a directory tree (*.py)."""
    findings = []
    if os.path.isfile(path):
        return lint_file(path)
    for root, _dirs, files in os.walk(path):
        for name in sorted(files):
            if name.endswith(".py"):
                findings.extend(lint_file(os.path.join(root, name)))
    return findings


def main(argv):
    paths = argv[1:] or [os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "backend",
        "tests")]
    findings = []
    for p in paths:
        findings.extend(lint_tree(p))
    for f in findings:
        print(f"{f['kind']}: {f['file']}:{f['line']}: {f['snippet']}")
    print(f"test-quality lint: {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
