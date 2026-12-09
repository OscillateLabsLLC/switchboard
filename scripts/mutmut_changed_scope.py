#!/usr/bin/env python3
"""Print the mutmut mutant-name globs for the package code a branch changes, one per line.

mutmut 3.10 makes mutants only in top-level functions (`<module>.x_<func>__mutmut_<n>`) and in methods
defined directly in a top-level class (`<module>.xǁ<Class>ǁ<method>__mutmut_<n>`). A nested function is
mutated as part of its outermost function. A changed line therefore maps to:
  - inside a function or method: that unit's mutants;
  - in a class body outside its methods (attributes, nested classes): every method of the class;
  - other module-level code (constants, assignments), or a file that does not parse: the whole module.
Imports, the module docstring, blank and comment-only lines map to nothing: they make no mutants, and the
functions that use a new import show up in the diff themselves.
Deleted files are skipped; a renamed file counts as new.

Usage (from the repo root):
    python scripts/mutmut_changed_scope.py origin/main | xargs -r mutmut run

Exit status: 0 with the globs on stdout (none when no mutable code changed); EXIT_SCOPE_TOO_LARGE with
nothing on stdout when more than --max-modules modules changed.
"""
import argparse
import ast
import re
import subprocess
import sys
from pathlib import PurePosixPath


PACKAGE_DIR = "ovos_switchboard"
EXIT_SCOPE_TOO_LARGE = 3
DEFAULT_MAX_MODULES = 10
CLASS_SEPARATOR = "ǁ"  # mutmut's CLASS_NAME_SEPARATOR
FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def is_mutated_source(path):
    """True for a package source file that mutmut mutates: not a test, not a non-Python file."""
    parts = PurePosixPath(path).parts
    if parts[0] != PACKAGE_DIR or not path.endswith(".py"):
        return False
    name = parts[-1]
    is_test_file = name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
    return not is_test_file and not {"test", "tests"} & set(parts[1:-1])


def module_name(path):
    """The dotted module name mutmut uses in mutant names (a package's __init__ is the package)."""
    module = path.removesuffix(".py").replace("/", ".")
    return module.removesuffix(".__init__")


def touched_lines_by_path(diff):
    """Map each file in a `git diff -U0` to the head-side line numbers its hunks touch."""
    touched = {}
    lines = None
    for row in diff.splitlines():
        if row.startswith("+++ "):
            target = row[4:]
            lines = touched.setdefault(target[2:], set()) if target.startswith("b/") else None
            continue
        hunk = _HUNK.match(row)
        if hunk and lines is not None:
            start, count = int(hunk.group(1)), int(hunk.group(2) or 1)
            # A pure deletion sits between head lines `start` and `start + 1`: count both neighbours.
            lines.update(range(start, start + count) if count else (start, start + 1))
    return touched


def _span(node):
    first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    return first, node.end_lineno


def _is_docstring(node):
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def _units(tree):
    """Yield (first line, last line, mutant-name key) for every mutmut unit, then for every class body.

    Module-level statements that make no mutants come with the key None.
    """
    for index, node in enumerate(tree.body):
        if isinstance(node, (ast.Import, ast.ImportFrom)) or (index == 0 and _is_docstring(node)):
            yield node.lineno, node.end_lineno, None
        elif isinstance(node, FUNCTION_NODES):
            yield (*_span(node), f"x_{node.name}__mutmut_*")
        elif isinstance(node, ast.ClassDef):
            prefix = f"x{CLASS_SEPARATOR}{node.name}{CLASS_SEPARATOR}"
            for method in node.body:
                if isinstance(method, FUNCTION_NODES):
                    yield (*_span(method), f"{prefix}{method.name}__mutmut_*")
            yield (*_span(node), f"{prefix}*")


def _holds_code(text):
    stripped = text.strip()
    return bool(stripped) and not stripped.startswith("#")


def globs_for_file(module, source, touched):
    """Map the touched line numbers of one source file to sorted mutant-name globs."""
    whole_module = [f"{module}.x_*", f"{module}.x{CLASS_SEPARATOR}*"]
    try:
        units = list(_units(ast.parse(source)))
    except SyntaxError:
        return whole_module
    source_lines = source.splitlines()
    keys = set()
    for line in sorted(touched):
        if line > len(source_lines) or not _holds_code(source_lines[line - 1]):
            continue
        unit = next((unit for unit in units if unit[0] <= line <= unit[1]), None)
        if unit is None:
            return whole_module
        keys.add(unit[2])
    return [f"{module}.{key}" for key in sorted(keys - {None})]


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def changed_scope(base, head, cwd="."):
    """Return {module: globs} for the package sources changed between the merge base of `base` and `head`."""
    diff = _git(cwd, "diff", "-U0", "--no-renames", "--diff-filter=AM", f"{base}...{head}", "--", PACKAGE_DIR)
    scope = {}
    for path, touched in sorted(touched_lines_by_path(diff).items()):
        if not is_mutated_source(path):
            continue
        module = module_name(path)
        globs = globs_for_file(module, _git(cwd, "show", f"{head}:{path}"), touched)
        if globs:
            scope[module] = globs
    return scope


def main(argv=None):
    """Print the globs for the change set; return the exit status."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base", help="the branch the change merges into, e.g. origin/main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--repo", default=".", help="the git work tree (default: the current directory)")
    parser.add_argument("--max-modules", type=int, default=DEFAULT_MAX_MODULES)
    args = parser.parse_args(argv)

    scope = changed_scope(args.base, args.head, cwd=args.repo)
    if len(scope) > args.max_modules:
        print(f"{len(scope)} modules changed, more than --max-modules {args.max_modules}: "
              "too many for a changed-code run.", file=sys.stderr)
        return EXIT_SCOPE_TOO_LARGE
    for globs in scope.values():
        print("\n".join(globs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
