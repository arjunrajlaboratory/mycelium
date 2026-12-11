"""Contracts for the shared guards named by the develop skill's risk families."""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path

import pytest

from mycelium_guards import Deadline, DeadlineExceeded, Verdict, is_within, same_file

# Case aliases, Unicode spellings, and hard links behave differently on APFS
# and ext4, so the macOS job must run this module.
pytestmark = pytest.mark.platform


# --- Verdict (family B: unproven pass) ---------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        (True, Verdict.VERIFIED),
        (False, Verdict.FAILED),
        (None, Verdict.UNVERIFIED),
        ("true", Verdict.UNVERIFIED),
        (1, Verdict.UNVERIFIED),
        (0, Verdict.UNVERIFIED),
        ([], Verdict.UNVERIFIED),
        ([True], Verdict.UNVERIFIED),
        ({"status": "ok"}, Verdict.UNVERIFIED),
    ],
)
def test_only_boolean_true_is_proof(raw: object, expected: Verdict) -> None:
    assert Verdict.from_check(raw) is expected


def test_verdict_cannot_be_used_as_a_bool() -> None:
    with pytest.raises(TypeError):
        bool(Verdict.UNVERIFIED)
    with pytest.raises(TypeError):
        if Verdict.VERIFIED:  # the idiom this guard exists to stop
            pass


def test_passed_is_true_only_for_verified() -> None:
    assert Verdict.VERIFIED.passed is True
    assert Verdict.UNVERIFIED.passed is False
    assert Verdict.FAILED.passed is False


@pytest.mark.parametrize(
    "inputs, expected",
    [
        ([], Verdict.UNVERIFIED),
        ([Verdict.VERIFIED], Verdict.VERIFIED),
        ([Verdict.VERIFIED, Verdict.VERIFIED], Verdict.VERIFIED),
        ([Verdict.VERIFIED, Verdict.UNVERIFIED], Verdict.UNVERIFIED),
        ([Verdict.UNVERIFIED, Verdict.FAILED], Verdict.FAILED),
        ([Verdict.VERIFIED, Verdict.FAILED, Verdict.VERIFIED], Verdict.FAILED),
        ([True, None], Verdict.UNVERIFIED),
        ([True, True], Verdict.VERIFIED),
    ],
)
def test_combine_needs_every_input_verified(inputs: list, expected: Verdict) -> None:
    assert Verdict.combine(inputs) is expected


def test_combine_accepts_a_generator() -> None:
    assert Verdict.combine(v for v in [Verdict.VERIFIED]) is Verdict.VERIFIED
    assert Verdict.combine(v for v in []) is Verdict.UNVERIFIED


# --- same_file and is_within (family C: path identity) -----------------------


def test_same_file_follows_symlinks_and_dotdot(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    target = real / "data.csv"
    target.write_text("x\n")
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real, target_is_directory=True)
    assert same_file(target, link_dir / "data.csv") is True
    assert same_file(target, link_dir / ".." / "real" / "data.csv") is True
    assert same_file(target, link_dir / "data.csv", follow_symlinks=False) is True


def test_same_file_sees_hard_links_and_rejects_copies(tmp_path: Path) -> None:
    a = tmp_path / "a.txt"
    a.write_text("same bytes\n")
    hard = tmp_path / "hard.txt"
    os.link(a, hard)
    copy = tmp_path / "copy.txt"
    copy.write_text("same bytes\n")
    assert same_file(a, hard) is True
    assert same_file(a, copy) is False


def test_same_file_is_unknown_when_a_path_cannot_be_examined(tmp_path: Path) -> None:
    a = tmp_path / "a.txt"
    a.write_text("x")
    assert same_file(a, tmp_path / "missing.txt") is None
    assert same_file(a, str(a) + "\0") is None


def test_same_file_sees_a_case_alias_where_the_volume_folds_case(tmp_path: Path) -> None:
    target = tmp_path / "Data.csv"
    target.write_text("x")
    alias = tmp_path / "data.CSV"
    if not alias.exists():
        assert same_file(target, alias) is None
        return
    assert same_file(target, alias) is True


def test_same_file_sees_unicode_spellings_where_the_volume_normalizes(tmp_path: Path) -> None:
    nfc = unicodedata.normalize("NFC", "café.csv")
    nfd = unicodedata.normalize("NFD", nfc)
    (tmp_path / nfc).write_text("x")
    if not (tmp_path / nfd).exists():
        assert same_file(tmp_path / nfc, tmp_path / nfd) is None
        return
    assert same_file(tmp_path / nfc, tmp_path / nfd) is True


def test_is_within_uses_identity_not_text(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "analysis").mkdir(parents=True)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    link_in = tmp_path / "repo-link"
    link_in.symlink_to(root, target_is_directory=True)
    escape = root / "escape"
    escape.symlink_to(outside, target_is_directory=True)

    assert is_within(root, root) is True
    assert is_within(root / "analysis", root) is True
    assert is_within(link_in / "analysis", root) is True
    assert is_within(root / "analysis" / ".." / ".." / "elsewhere", root) is False
    assert is_within(escape, root) is False
    assert is_within(outside, root) is False
    # A sibling whose name only starts with the root's name is not inside it.
    sibling = tmp_path / "repo-other"
    sibling.mkdir()
    assert is_within(sibling, root) is False


def test_is_within_is_unknown_when_the_root_is_missing(tmp_path: Path) -> None:
    assert is_within(tmp_path, tmp_path / "no-such-root") is None


# --- Deadline (family G: unbounded work) -------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_deadline_is_armed_at_creation() -> None:
    clock = FakeClock()
    deadline = Deadline(5, clock=clock)
    clock.now += 3
    assert deadline.remaining() == pytest.approx(2)
    assert not deadline.expired
    clock.now += 2
    assert deadline.expired
    with pytest.raises(DeadlineExceeded):
        deadline.check()


def test_timeout_never_exceeds_the_deadline_and_never_returns_zero() -> None:
    clock = FakeClock()
    deadline = Deadline(4, clock=clock)
    assert deadline.timeout() == pytest.approx(4)
    assert deadline.timeout(cap=1) == pytest.approx(1)
    clock.now += 3.5
    assert deadline.timeout(cap=10) == pytest.approx(0.5)
    clock.now += 1
    with pytest.raises(DeadlineExceeded):
        deadline.timeout(cap=10)


def test_child_budget_ends_no_later_than_its_parent() -> None:
    clock = FakeClock()
    parent = Deadline(2, clock=clock)
    assert parent.child(10).remaining() == pytest.approx(2)
    assert parent.child(1).remaining() == pytest.approx(1)


def test_negative_budget_is_already_expired() -> None:
    clock = FakeClock()
    assert Deadline(-1, clock=clock).expired
    assert issubclass(DeadlineExceeded, TimeoutError)


@pytest.mark.parametrize("cap", [0, -1])
def test_a_spent_cap_raises_instead_of_returning_zero(cap: float) -> None:
    deadline = Deadline(5, clock=FakeClock())
    with pytest.raises(DeadlineExceeded):
        deadline.timeout(cap=cap)


def test_non_finite_budgets_and_caps_are_rejected() -> None:
    for seconds in (float("inf"), float("nan")):
        with pytest.raises(ValueError):
            Deadline(seconds, clock=FakeClock())
    with pytest.raises(ValueError):
        Deadline(5, clock=FakeClock()).timeout(cap=float("nan"))


def test_is_within_answers_only_for_paths_that_exist_as_written(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "file.txt").write_text("x")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    dangling = root / "dangling"
    dangling.symlink_to(outside / "missing-target")
    assert is_within(root / "file.txt", root) is True
    # A regular file cannot have children or be used as a directory.
    assert is_within(root / "file.txt" / "child", root) is None
    assert is_within(f"{root / 'file.txt'}/.", root) is None
    assert is_within(f"{root / 'file.txt'}/", root) is None
    # A missing component, even followed by "..", is unknown.
    assert is_within(root / "missing" / ".." / ".." / "elsewhere", root) is None
    assert is_within(root / "new" / "file.py", root) is None
    # A dangling symlink inside the root is not treated as a missing file.
    assert is_within(dangling, root) is None
    assert is_within(dangling / "x", root) is None


def test_is_within_handles_a_symlink_loop(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    loop = root / "loop"
    loop.symlink_to(loop)
    assert is_within(loop / "x", root) is None
