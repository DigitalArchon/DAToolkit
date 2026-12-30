"""The code every DA app shares is one copy, byte for byte (the cross-app standard, Nov 2026). DA
Toolkit's llm/ holds the canonical tee.py, private_mode.py, dcap.py, nras.py, ethsig.py and
tinfoil_direct.py (DA Vibe Manager's and DA Private Coder's tests hold theirs to these); sdk_guard.py's
canonical copy is SealedLore's providers/sdk_guard.py, and this one may differ from it only in its imports
and its docstrings' paths; tinfoil_v3.py's is SealedLore's too, and this one may differ from it only in its
module docstring (it imports the standard library alone, and is run by path as a process of its own);
no_telemetry.py's is SealedLore's no_telemetry.py, and this one is that file byte for byte; tee_price.py's
is DA Assistant's (Dec 2026), and this one may differ from it only in its module docstring. A
drift is a failing test here, not a finding of the next review: a change is made in the canonical copy
first, then copied. Skipped where SealedLore's repository isn't beside this one."""

import re
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "src" / "datoolkit" / "llm"
SEALEDLORE = Path(__file__).resolve().parents[1].parent / "SealedLore" / "src" / "sealedlore" / "providers"
ASSISTANT = Path(__file__).resolve().parents[1].parent / "DAAssistant" / "assistant"

_NAMES = re.compile(r"datoolkit|sealedlore")
# the docstrings' paths: llm/tee.py here, providers/tee.py there
_PATHS = re.compile(r"\b(llm|providers)/")
# a top-level import statement (never a docstring's line that begins "from SealedLore (its …")
_IMPORT = re.compile(r"(import [\w.]+|from [\w.]+ import )")


def normalised(text: str) -> list[str]:
    """`text` without its top-level import statements (a parenthesised one with its continuation lines),
    each app's package the same word, and the docstrings' paths the same."""
    out, in_import = [], False
    for line in text.splitlines():
        if in_import:
            in_import = ")" not in line
            continue
        if _IMPORT.match(line):
            in_import = "(" in line and ")" not in line
            continue
        out.append(_PATHS.sub("DIR/", _NAMES.sub("APP", line)))
    return out


@pytest.mark.skipif(not SEALEDLORE.is_dir(), reason="SealedLore's repository isn't beside this one")
def test_sdk_guard_is_sealedlores_copy():
    ours, theirs = normalised((HERE / "sdk_guard.py").read_text()), normalised((SEALEDLORE / "sdk_guard.py").read_text())
    if ours != theirs:
        first = next((i for i, (a, b) in enumerate(zip(ours, theirs)) if a != b), min(len(ours), len(theirs)))
        pytest.fail(f"sdk_guard.py differs from SealedLore's at line {first + 1} (normalised): "
                    f"{ours[first:first + 1]!r} here, {theirs[first:first + 1]!r} there. Change SealedLore's copy "
                    "first, then copy it here.")


def without_module_docstring(path: Path) -> list[str]:
    """The file's lines but its module docstring: what tinfoil_v3.py's copies hold alike."""
    import ast

    text = path.read_text(encoding="utf-8")
    first = ast.parse(text).body[0]
    dropped = set()
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        dropped = set(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    return [line for number, line in enumerate(text.splitlines(), 1) if number not in dropped]


@pytest.mark.skipif(not SEALEDLORE.is_dir(), reason="SealedLore's repository isn't beside this one")
def test_no_telemetry_is_sealedlores_copy_byte_for_byte():
    ours = (HERE.parent / "no_telemetry.py").read_bytes()
    theirs = (SEALEDLORE.parent / "no_telemetry.py").read_bytes()
    assert ours == theirs, "no_telemetry.py has drifted from SealedLore's copy (change theirs first, then copy it)"


@pytest.mark.skipif(not SEALEDLORE.is_dir(), reason="SealedLore's repository isn't beside this one")
def test_tinfoil_v3_is_sealedlores_copy_line_for_line():
    ours, theirs = without_module_docstring(HERE / "tinfoil_v3.py"), without_module_docstring(SEALEDLORE / "tinfoil_v3.py")
    if ours != theirs:
        import difflib

        diff = "\n".join(difflib.unified_diff(theirs, ours, "SealedLore", "DA Toolkit", lineterm="", n=1))
        pytest.fail(f"tinfoil_v3.py has drifted from SealedLore's copy (change theirs first):\n{diff[:4000]}")


@pytest.mark.skipif(not (ASSISTANT / "tee_price.py").is_file(), reason="DA Assistant's repository isn't beside this one")
def test_tee_price_is_da_assistants_copy_line_for_line():
    ours, theirs = without_module_docstring(HERE / "tee_price.py"), without_module_docstring(ASSISTANT / "tee_price.py")
    if ours != theirs:
        import difflib

        diff = "\n".join(difflib.unified_diff(theirs, ours, "DA Assistant", "DA Toolkit", lineterm="", n=1))
        pytest.fail(f"tee_price.py has drifted from DA Assistant's copy (change theirs first):\n{diff[:4000]}")


def test_imports_are_dropped_whole_and_names_and_paths_mapped():
    text = ("import a\nfrom .x import (b,\n    c)\nfrom sealedlore.providers.y import d\n"
            "x = 'datoolkit llm/tee.py providers/tee.py'\nfrom SealedLore (its copy, kept)\n    import json\n")
    assert normalised(text) == ["x = 'APP DIR/tee.py DIR/tee.py'", "from SealedLore (its copy, kept)", "    import json"]
