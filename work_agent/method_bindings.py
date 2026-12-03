"""Bind complete filename literals in a saved program to this run's selected files."""

import ast
import json
import subprocess
import sys


def bind(code, names):
    if all(before == after for before, after in names.items()):
        return code
    # Parsing a deeply nested Python expression can exhaust the parser's stack.
    # Only this bounded child parses source. The workbench executes it in WASI.
    try:
        child = subprocess.run(
            ["/usr/bin/prlimit", "--as=134217728", "--cpu=2", "--core=0", "--",
             sys.executable, "-I", __file__],
            input=json.dumps([code, names]), text=True, encoding="utf-8",
            capture_output=True, timeout=5, env={},
        )
    except subprocess.TimeoutExpired:
        raise ValueError("The saved script could not be bound within the parser limits.") from None
    if child.returncode:
        raise ValueError("Cannot bind this script to renamed files. Use complete filename or path literals, "
                         "or run a new program for these inputs.")
    return child.stdout


def _bound_source(code, names):
    renamed = {old for old, new in names.items() if old != new}
    tree = ast.parse(code)
    missing = {name for name in renamed if "/" not in name}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, (str, bytes)):
            continue
        value = node.value
        literal = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
        if literal in names:
            new = names[literal]
            if new != literal:
                node.value = new.encode("utf-8") if isinstance(value, bytes) else new
                missing.discard(literal.rsplit("/", 1)[-1])
        elif any(old in literal for old in renamed):
            # Embedded prose, URLs and formulas can have their own escaping rules.
            # Reject ambiguous substitutions rather than editing result data.
            raise ValueError("Embedded filename")
    if missing:
        # Positional directory enumeration could change meaning after a rename.
        raise ValueError("No complete literal for a renamed file")
    return ast.unparse(tree)


if __name__ == "__main__":
    try:
        sys.stdout.write(_bound_source(*json.load(sys.stdin)))
    except (ValueError, SyntaxError, RecursionError):
        sys.exit(1)
