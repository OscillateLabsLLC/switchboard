"""scripts/mutmut_changed_scope.py: a branch's diff -> the mutmut mutant-name globs for the code it changes."""
import importlib.util
import subprocess
import textwrap
from pathlib import Path

import pytest


_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "mutmut_changed_scope.py"
_spec = importlib.util.spec_from_file_location("mutmut_changed_scope", _SCRIPT)
scope = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scope)

SOURCE = textwrap.dedent('''\
    """Module docstring."""
    import os

    LIMIT = 3


    def plain(a):
        return a + 1


    @decorated
    def with_decorator(a):
        def inner(b):
            return b * 2
        return inner(a)


    class Thing:
        size = 2

        def method(self):
            return self.size - 1

        async def later(self):
            return 0

        class Nested:
            def deep(self):
                return 1
    ''')
# Line numbers in SOURCE, so each test names the line it touches.
LINE_DOCSTRING, LINE_IMPORT, LINE_CONSTANT, LINE_BLANK = 1, 2, 4, 5
LINE_PLAIN_BODY = 8
LINE_DECORATOR, LINE_INNER_BODY = 11, 14
LINE_CLASS_ATTR, LINE_METHOD_BODY, LINE_ASYNC_BODY, LINE_NESTED_CLASS_BODY = 19, 22, 25, 29
MODULE = "ovos_switchboard.core.thing"


def globs(*lines):
    return scope.globs_for_file(MODULE, SOURCE, set(lines))


def test_function_body_change_selects_that_function():
    assert globs(LINE_PLAIN_BODY) == [f"{MODULE}.x_plain__mutmut_*"]


def test_decorator_line_belongs_to_its_function():
    assert globs(LINE_DECORATOR) == [f"{MODULE}.x_with_decorator__mutmut_*"]


def test_nested_function_maps_to_outermost_function():
    assert globs(LINE_INNER_BODY) == [f"{MODULE}.x_with_decorator__mutmut_*"]


def test_method_uses_class_separator():
    assert globs(LINE_METHOD_BODY, LINE_ASYNC_BODY) == [
        f"{MODULE}.xǁThingǁlater__mutmut_*",
        f"{MODULE}.xǁThingǁmethod__mutmut_*",
    ]


def test_class_attribute_selects_whole_class():
    assert globs(LINE_CLASS_ATTR) == [f"{MODULE}.xǁThingǁ*"]


def test_nested_class_method_selects_enclosing_class():
    assert globs(LINE_NESTED_CLASS_BODY) == [f"{MODULE}.xǁThingǁ*"]


def test_module_level_code_falls_back_to_whole_module():
    assert globs(LINE_CONSTANT, LINE_PLAIN_BODY) == [f"{MODULE}.x_*", f"{MODULE}.xǁ*"]


def test_imports_and_module_docstring_select_nothing():
    assert not globs(LINE_IMPORT, LINE_DOCSTRING)
    multiline_import = "from os import (\n    path,\n    sep,\n)\n\n\ndef f():\n    return sep\n"
    assert scope.globs_for_file(MODULE, multiline_import, {3, 8}) == [f"{MODULE}.x_f__mutmut_*"]


def test_blank_and_comment_lines_select_nothing():
    assert not globs(LINE_BLANK)
    assert not scope.globs_for_file(MODULE, "# a comment\n\nX = 1\n", {1, 2})


def test_unparsable_source_falls_back_to_whole_module():
    assert scope.globs_for_file(MODULE, "def broken(:\n", {1}) == [f"{MODULE}.x_*", f"{MODULE}.xǁ*"]


@pytest.mark.parametrize("path, module", [
    ("ovos_switchboard/core/router.py", "ovos_switchboard.core.router"),
    ("ovos_switchboard/core/__init__.py", "ovos_switchboard.core"),
    ("ovos_switchboard/__init__.py", "ovos_switchboard"),
])
def test_module_name(path, module):
    assert scope.module_name(path) == module


@pytest.mark.parametrize("path, mutated", [
    ("ovos_switchboard/core/router.py", True),
    ("ovos_switchboard/core/data.json", False),
    ("ovos_switchboard/core/test_router.py", False),
    ("ovos_switchboard/core/router_test.py", False),
    ("ovos_switchboard/conftest.py", False),
    ("ovos_switchboard/tests/helpers.py", False),
    ("test/test_router.py", False),
    ("scripts/check_harness.py", False),
    ("README.md", False),
])
def test_only_package_sources_are_mutated(path, mutated):
    assert scope.is_mutated_source(path) is mutated


def test_parse_diff_line_ranges():
    diff = textwrap.dedent("""\
        diff --git a/ovos_switchboard/a.py b/ovos_switchboard/a.py
        --- a/ovos_switchboard/a.py
        +++ b/ovos_switchboard/a.py
        @@ -3 +3 @@ def f():
        @@ -10,0 +11,2 @@ def g():
        @@ -20,3 +22,0 @@ def h():
        diff --git a/ovos_switchboard/gone.py b/ovos_switchboard/gone.py
        deleted file mode 100644
        --- a/ovos_switchboard/gone.py
        +++ /dev/null
        @@ -1,2 +0,0 @@
        diff --git a/ovos_switchboard/new.py b/ovos_switchboard/new.py
        new file mode 100644
        --- /dev/null
        +++ b/ovos_switchboard/new.py
        @@ -0,0 +1,3 @@
        """)
    assert scope.touched_lines_by_path(diff) == {
        "ovos_switchboard/a.py": {3, 11, 12, 22, 23},  # +22,0: deleted after line 22, so 22 and 23 count
        "ovos_switchboard/new.py": {1, 2, 3},
    }


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


@pytest.fixture(name="repo")
def _repo(tmp_path):
    pkg = tmp_path / "ovos_switchboard"
    pkg.mkdir()
    (pkg / "kept.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return 2\n")
    (pkg / "doomed.py").write_text("def gone():\n    return 0\n")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    return tmp_path


def test_scope_from_git_diff(repo):
    pkg = repo / "ovos_switchboard"
    (pkg / "kept.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return 3\n")
    (pkg / "doomed.py").unlink()
    (pkg / "notes.txt").write_text("not python\n")
    (pkg / "test_helpers.py").write_text("def helper():\n    return 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    assert scope.changed_scope("main", "HEAD", cwd=repo) == {
        "ovos_switchboard.kept": ["ovos_switchboard.kept.x_g__mutmut_*"],
    }


def test_main_prints_globs(repo, capsys):
    (repo / "ovos_switchboard" / "kept.py").write_text("def f():\n    return 5\n\n\ndef g():\n    return 2\n")
    _git(repo, "commit", "-q", "-am", "change")
    assert scope.main(["main", "--repo", str(repo)]) == 0
    assert capsys.readouterr().out == "ovos_switchboard.kept.x_f__mutmut_*\n"


def test_main_signals_scope_too_large(repo, capsys):
    pkg = repo / "ovos_switchboard"
    for i in range(3):
        (pkg / f"m{i}.py").write_text("def f():\n    return 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "many")
    assert scope.main(["main", "--repo", str(repo), "--max-modules", "2"]) == scope.EXIT_SCOPE_TOO_LARGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "3 modules" in captured.err
