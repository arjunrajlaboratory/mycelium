"""Every reviewed answer in testdata/corpora still holds.

The corpora keep every reviewer's input for a classifier or parser function
(see ``tools/corpus_flip_check.py`` and the develop skill, step 3). Inputs with
an ``expect`` are reviewed answers and run here on every CI run; the others
are tracked only for changed answers by the flip check.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

CORPORA = Path(__file__).resolve().parent / "testdata" / "corpora"


def _cases() -> list:
    params = []
    for corpus in sorted(CORPORA.glob("*.jsonl")):
        lines = corpus.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            case = json.loads(line)
            if "expect" in case:
                params.append(pytest.param(corpus, case, id=f"{corpus.stem}:{number}"))
    return params


def test_every_corpus_names_a_function_and_parses() -> None:
    corpora = sorted(CORPORA.glob("*.jsonl"))
    assert corpora, "the seed corpus is missing"
    for corpus in corpora:
        module, _, function = corpus.stem.rpartition(".")
        assert callable(getattr(importlib.import_module(module), function)), corpus.name
        for line in corpus.read_text(encoding="utf-8").splitlines():
            if line.strip():
                case = json.loads(line)
                assert isinstance(case.get("args", []), list), corpus.name
                assert isinstance(case.get("kwargs", {}), dict), corpus.name
                assert set(case) <= {"args", "kwargs", "note", "expect"}, corpus.name


@pytest.mark.parametrize("corpus, case", _cases())
def test_reviewed_answers_hold(corpus: Path, case: dict, tmp_path: Path) -> None:
    module, _, function = corpus.stem.rpartition(".")
    fn = getattr(importlib.import_module(module), function)

    def fill(value):
        if isinstance(value, str):
            return value.replace("@TMPDIR@", str(tmp_path))
        if isinstance(value, list):
            return [fill(v) for v in value]
        if isinstance(value, dict):
            return {k: fill(v) for k, v in value.items()}
        return value

    result = fn(*fill(case.get("args", [])), **fill(case.get("kwargs", {})))
    assert json.loads(json.dumps(result, default=str)) == case["expect"], case.get("note")
