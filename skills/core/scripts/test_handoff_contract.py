"""One handoff contract across every text that asks for the handoff.

The 0.12.0 Claude Code lifecycle audit found the post-action reminder asking
for `### Locked decisions` and `### Dead ends` subsections while SessionStart,
the audit prompt and Stop asked only for the five `##` headings, so an agent
following all three got conflicting instructions. The subsections are optional
(issue #91 added them to the template and left the five required headings
unchanged), and `finalize_handoff.HANDOFF_OPTIONAL_SUBSECTIONS_RULE` is the one
statement of that. Each text below must carry it verbatim, and no text may
describe the subsections any other way.
"""

from __future__ import annotations

import json
from pathlib import Path
import re

import pytest

from finalize_handoff import (
    HANDOFF_OPTIONAL_SUBSECTIONS_RULE as RULE,
    HANDOFF_SCHEMAS,
    handoff_is_complete_after_cleanup,
)
from test_codex_compatibility import _repo, _run_hook
from test_multi_session_concurrency import (
    NUMBERED_HANDOFF,
    _run_state,
    _scoped_work_with_handoff,
    _stop,
)

# Runs the shared hooks through test_codex_compatibility's helpers.
pytestmark = pytest.mark.platform

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
HEADINGS = HANDOFF_SCHEMAS[0]
# Where the rule is defined; its source splits the sentence across literals.
CANONICAL = PLUGIN_ROOT / "skills" / "core" / "scripts" / "finalize_handoff.py"
# The develop skill documents the rule for maintainers; it gives no handoff
# instruction to an agent writing one.
MAINTAINER_DOCS = PLUGIN_ROOT / "skills" / "develop"
SUBSECTIONS = ("### Locked decisions", "### Dead ends — do not redo")

# Every shipped text that states the handoff structure. A new copy anywhere
# under skills/ or hooks/ is found by the sweep below, not by this list.
DOCUMENTS = (
    "skills/core/SKILL.md",
    "skills/core/templates/MYCELIUM.md.template",
    "skills/lifecycle-audit/references/child-task-prompt.md",
    "skills/lifecycle-audit/references/audit-protocol.md",
    "skills/core/hooks/mycelium-health.sh",
    "skills/core/hooks/mycelium-post-action.sh",
    "skills/core/hooks/mycelium-stop-check.sh",
)


def _flat(text: str) -> str:
    """Join wrapped lines and drop shell escapes, so a rule reads one way."""
    return re.sub(r"\s+", " ", text.replace("\\`", "`"))


def _occurrences(text: str) -> int:
    return _flat(text).count(_flat(RULE))


def _shipped_texts():
    for top in ("skills", "hooks"):
        for path in sorted((PLUGIN_ROOT / top).rglob("*")):
            # Judge the checkout-relative path: a checkout that itself sits
            # under a directory named testdata must still be swept.
            parts = path.relative_to(PLUGIN_ROOT).parts
            if (
                not path.is_file()
                or path.name.startswith("test_")
                or "testdata" in parts
                or "__pycache__" in parts
                or path == CANONICAL
                or MAINTAINER_DOCS in path.parents
                or path.suffix not in {".md", ".sh", ".py", ".template", ".json", ".toml"}
            ):
                continue
            yield path, path.read_text(encoding="utf-8")


def test_rule_names_the_required_headings_and_both_subsections() -> None:
    for heading in ("## Key decisions made", "## Blockers & surprises"):
        assert heading in HEADINGS
        assert f"`{heading}`" in RULE
    for subsection in SUBSECTIONS:
        assert f"`{subsection}`" in RULE
    assert "are optional; Stop accepts a handoff without them." in RULE


def test_rule_stays_short_for_the_session_start_budget() -> None:
    # SessionStart's handoff directive is usually its longest, and
    # hook_budget.py cuts the longest directive to its first sentence once the
    # context passes 6000 characters, dropping the body, Current-state and
    # fallback guidance Stop acceptance depends on. Every character the rule
    # adds brings that cut closer.
    assert len(RULE) <= 210, len(RULE)


@pytest.mark.parametrize("relative", DOCUMENTS)
def test_each_handoff_instruction_carries_the_rule_verbatim(relative: str) -> None:
    text = (PLUGIN_ROOT / relative).read_text(encoding="utf-8")
    assert _occurrences(text) >= 1, relative


# A subsection named as a heading, short forms included ("### Dead ends").
# Ordinary prose ("note dead ends worth revisiting") is not a handoff heading.
_NAMES_A_SUBSECTION = re.compile(r"###\s*(?:locked decisions|dead ends)", re.IGNORECASE)
_FENCED_BLOCK = re.compile(r"^ *```.*?^ *```", re.MULTILINE | re.DOTALL)
_WHY = (
    "names a handoff subsection outside HANDOFF_OPTIONAL_SUBSECTIONS_RULE; "
    "the subsections are optional, so state them only with that sentence"
)


def _is_handoff_example(block: str) -> bool:
    """A fenced sample handoff: all five headings as heading lines.

    A prompt the audit launcher sends (child-task-prompt.md's ```text body)
    names the headings inline, so it is not an example and is checked."""
    lines = {line.strip() for line in block.splitlines()}
    return all(heading in lines for heading in HEADINGS)


def _handoff_examples(text: str) -> list[str]:
    return [block for block in _FENCED_BLOCK.findall(text) if _is_handoff_example(block)]


def _prose(path: Path, text: str) -> str:
    """The text an agent reads as instruction: sample handoffs and every copy
    of the rule removed. Nothing left may name a subsection."""
    for example in _handoff_examples(text):
        text = text.replace(example, " ")
    return _flat(text).replace(_flat(RULE), " ")


def test_every_shipped_text_naming_a_subsection_states_it_is_optional() -> None:
    # A future text that asks for the subsections must say the same thing.
    naming = []
    for path, text in _shipped_texts():
        if _NAMES_A_SUBSECTION.search(_flat(text)):
            naming.append(path.relative_to(PLUGIN_ROOT).as_posix())
            assert _occurrences(text) >= 1, f"{path} {_WHY}"
    assert set(DOCUMENTS) <= set(naming)


def test_no_text_describes_the_subsections_outside_the_rule() -> None:
    # The 0.12.0 reminder put "(ending with a ### Locked decisions subsection)"
    # inside the required-heading list, in a file that a presence-only check
    # would have passed. Outside the rule (and fenced examples), no shipped
    # text may mention the subsections at all.
    for path, text in _shipped_texts():
        match = _NAMES_A_SUBSECTION.search(_prose(path, text))
        assert match is None, f"{path}: {match and match.group(0)!r} {_WHY}"


def test_every_sample_handoff_marks_the_subsections_optional() -> None:
    # Sample handoffs are exempt from the check above, so each one that shows
    # a subsection must mark its body optional.
    examples = {
        path: _handoff_examples(text) for path, text in _shipped_texts()
    }
    skill = PLUGIN_ROOT / "skills/core/SKILL.md"
    assert len(examples[skill]) == 1
    for path, blocks in examples.items():
        for block in blocks:
            lines = [line.strip() for line in block.splitlines()]
            for index, line in enumerate(lines):
                if _NAMES_A_SUBSECTION.match(line):
                    body = lines[index + 1]
                    assert body.startswith("- [Optional."), (path, body)


def test_the_dispatched_audit_prompt_is_checked_not_exempted() -> None:
    # The launcher extracts child-task-prompt.md's ```text block and sends it;
    # a contradiction there reaches the agent.
    prompt = (
        PLUGIN_ROOT / "skills/lifecycle-audit/references/child-task-prompt.md"
    ).read_text(encoding="utf-8")
    body = re.search(r"```text\n(.*?)```", prompt, re.S).group(1)
    assert not _is_handoff_example(body)
    assert _occurrences(body) == 1
    contradicted = prompt.replace(
        "Then end your turn again", "Always include ### Locked decisions. Then end your turn again"
    )
    assert contradicted != prompt
    assert _NAMES_A_SUBSECTION.search(_prose(Path("child-task-prompt.md"), contradicted))


def test_validator_accepts_the_handoff_with_and_without_the_subsections() -> None:
    plain = "\n\n".join(f"{heading}\n- None." for heading in HEADINGS) + "\n"
    assert handoff_is_complete_after_cleanup(plain)
    with_subsections = plain.replace(
        "## Blockers & surprises\n",
        "### Locked decisions\n- None.\n\n## Blockers & surprises\n",
    ).replace(
        "## Current state\n",
        "### Dead ends — do not redo\n- None.\n\n## Current state\n",
    )
    assert with_subsections != plain
    assert handoff_is_complete_after_cleanup(with_subsections)


def test_session_start_and_post_action_carry_the_rule(tmp_path) -> None:
    repo = _repo(tmp_path)
    session_id = "handoff-contract-root"
    state = _run_state(repo, "codex", session_id)

    started = _run_hook(
        "mycelium-health.sh",
        repo,
        {"cwd": str(repo), "source": "startup", "session_id": session_id},
    )
    assert started.returncode == 0, started.stderr
    context = json.loads(started.stdout)["hookSpecificOutput"]["additionalContext"]
    handoff_line = next(
        line for line in context.splitlines() if "SESSION HANDOFF PATH" in line
    )
    assert handoff_line.count(RULE) == 1
    # 649 characters before the rule, 855 with it. hook_budget.py cuts the
    # longest SessionStart directive to its first sentence first, so growth
    # here costs the Stop-critical guidance in projects near the 6000 limit.
    without_path = handoff_line.replace(f"{state}/last-session.md", "/last-session.md")
    assert len(without_path) <= 870, len(without_path)
    for subsection in SUBSECTIONS:
        assert context.count(subsection) == 1

    (repo / "analysis.py").write_text("print(1)\n", encoding="utf-8")
    acted = _run_hook(
        "mycelium-post-action.sh",
        repo,
        {
            "cwd": str(repo),
            "session_id": session_id,
            "tool_name": "Bash",
            "tool_input": {"command": "python analysis.py"},
        },
    )
    assert acted.returncode == 0, acted.stderr
    directive = json.loads(acted.stdout)["hookSpecificOutput"]["additionalContext"]
    handoff_step = directive[directive.index("Handoff:"):]
    assert handoff_step.count(RULE) == 1
    # The subsections appear only inside the rule, never as required.
    for subsection in SUBSECTIONS:
        assert directive.count(subsection) == 1


def test_stop_block_carries_the_rule(tmp_path) -> None:
    session_id = "handoff-contract-stop-root"
    repo, _state, _private = _scoped_work_with_handoff(
        tmp_path, session_id, NUMBERED_HANDOFF.read_text(encoding="utf-8")
    )
    blocked = _stop(repo, session_id, False)
    assert blocked.returncode == 0, blocked.stderr
    reason = json.loads(blocked.stdout)["reason"]
    assert reason.count(RULE) == 1
    for subsection in SUBSECTIONS:
        assert reason.count(subsection) == 1
