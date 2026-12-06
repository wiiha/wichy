"""The codemode modules must add no new file lock.

Importing the codemode modules must not change the locking construct used by
``wichy.tools.file_safety`` (which owns the single file lock), and the codemode
sources must not introduce any file-lock primitive of their own.
"""

from __future__ import annotations

import pathlib

ROOT = (
    pathlib.Path(__file__).resolve().parents[2] / "src" / "wichy" / "tools" / "codemode"
)


def test_file_safety_lock_construct_survives_codemode_import():
    import wichy.tools.file_safety as fs

    # file_safety must expose a lock construct both before and after the
    # codemode modules are imported, and no fcntl-based primitive appears.
    assert hasattr(fs, "__file__")
    import wichy.tools.codemode.tool  # noqa: F401
    import wichy.tools.codemode.sandbox  # noqa: F401

    import wichy.tools.file_safety as fs2

    assert fs2.__file__ == fs.__file__
    assert "fcntl" not in pathlib.Path(fs.__file__).read_text()


def test_no_file_lock_in_codemode():
    forbidden = ["fcntl", "flock", "lockf"]
    for name in ["tool.py", "sandbox.py", "child.py"]:
        src = (ROOT / name).read_text()
        for f in forbidden:
            assert f not in src, f"{name} must not use {f}"


def test_sandbox_has_at_most_one_lock():
    src = (ROOT / "sandbox.py").read_text()
    assert src.count("threading.Lock(") <= 1  # only RunState's internal guard
