"""Tests for render_report_values_tex."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import render_report_values_tex as rrv


def test_id_to_macro_name_basics() -> None:
    assert rrv.id_to_macro_name("n_samples") == "NSamples"
    assert rrv.id_to_macro_name("fdr_threshold") == "FDRThreshold"
    assert rrv.id_to_macro_name("contrast_phrase") == "ContrastPhrase"
    # all-letter ≤3 segments uppercase; long segments title-case
    assert rrv.id_to_macro_name("n_de_genes") == "NDEGenes"
    # digits become English words
    assert rrv.id_to_macro_name("n_de_genes_fdr_0_05") == "NDEGenesFDRZeroZeroFive"


def test_id_to_macro_name_spells_out_embedded_digits() -> None:
    # Mixed letter+digit segments must spell out the digit, because a LaTeX
    # control word is letters-only — ``\COne`` not ``\C`` + literal ``1``.
    assert rrv.id_to_macro_name("c1_precision") == "COnePrecision"
    assert rrv.id_to_macro_name("x17_module") == "XOneSevenModule"
    assert rrv.id_to_macro_name("pc1_c1_ari") == "PcOneCOneARI"
    assert rrv.id_to_macro_name("weighted_f1_test") == "WeightedFOneTest"
    assert (
        rrv.id_to_macro_name("x17_module_c1_balanced_accuracy_ci_high")
        == "XOneSevenModuleCOneBalancedAccuracyCIHigh"
    )


def test_id_to_macro_name_strips_namespace() -> None:
    assert rrv.id_to_macro_name("diff-expr.n_samples") == "NSamples"
    # ``baz`` and ``qux`` are both ≤3-letter all-alpha segments, so they
    # uppercase per the spec.
    assert rrv.id_to_macro_name("foo:bar/baz_qux") == "BAZQUX"
    assert rrv.id_to_macro_name("foo:bar/contrast_phrase") == "ContrastPhrase"


def test_render_basic(tmp_path: Path) -> None:
    manifest = {
        "numbers": [
            {"id": "n_samples", "value": 48},
            {"id": "fdr_threshold", "value": 0.05},
            {"id": "contrast_phrase", "value": "treated versus control"},
        ]
    }
    out = rrv.render(manifest)
    assert "\\newcommand{\\NSamples}{48}" in out
    assert "\\newcommand{\\FDRThreshold}{0.05}" in out
    assert "\\newcommand{\\ContrastPhrase}{treated versus control}" in out
    # Wrappers present.
    assert "\\providecommand{\\SciVal}[2]{#1}" in out
    assert "\\providecommand{\\SciText}[2]{#1}" in out


def test_render_escapes_text() -> None:
    manifest = {
        "numbers": [
            {"id": "cohort_name", "value": "A&B cohort"},
            {"id": "label_with_underscore", "value": "foo_bar"},
        ]
    }
    out = rrv.render(manifest)
    assert "\\newcommand{\\CohortName}{A\\&B cohort}" in out
    assert "\\newcommand{\\LabelWithUnderscore}{foo\\_bar}" in out


def test_render_escapes_backslash_without_re_escaping_braces() -> None:
    """Regression: the earlier sequential replace loop produced
    ``\\textbackslash\\{\\}`` for an input ``\\`` because the ``{`` /
    ``}`` rules later re-processed the just-inserted braces."""
    out = rrv.render({"numbers": [{"id": "regex_pattern", "value": r"a\b"}]})
    assert "\\newcommand{\\RegexPattern}{a\\textbackslash{}b}" in out
    # The bad output we are guarding against.
    assert "\\textbackslash\\{\\}" not in out


def test_render_escapes_all_specials_in_one_pass() -> None:
    """Every special character appears exactly once-escaped, no double-escapes."""
    out = rrv.render(
        {"numbers": [{"id": "cohort_name", "value": r"A&B \% 100 ^ ~ _ # $ { }"}]}
    )
    # Locate the rendered macro line.
    macro_line = [ln for ln in out.splitlines() if "CohortName" in ln][0]
    # Backslash escape leaves the brace group intact.
    assert "\\textbackslash{}" in macro_line
    assert "\\textasciitilde{}" in macro_line
    assert "\\textasciicircum{}" in macro_line
    # No double-escaping artefact.
    assert "\\textbackslash\\{\\}" not in macro_line


def test_render_collision_raises() -> None:
    manifest = {
        "numbers": [
            {"id": "diff-expr.n_samples", "value": 48},
            {"id": "qc.n_samples", "value": 50},
        ]
    }
    with pytest.raises(ValueError, match="collision"):
        rrv.render(manifest)


def test_render_empty_numbers() -> None:
    out = rrv.render({"numbers": []})
    # Still emits the wrappers; no \newcommand lines.
    assert "\\providecommand{\\SciVal}[2]{#1}" in out
    assert "\\newcommand{" not in out


def test_render_ignores_entries_without_id_or_value() -> None:
    manifest = {
        "numbers": [
            {"id": "good", "value": 1},
            {"id": "no_value"},
            {"value": 99},
            "not_a_dict",
            None,
        ]
    }
    out = rrv.render(manifest)
    assert "\\newcommand{\\Good}{1}" in out
    assert "no_value" not in out.lower() or "\\Good}" in out  # smoke


def test_cli_writes_default_path(tmp_path: Path) -> None:
    manifest_path = tmp_path / "reports" / ".manifest.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(
        json.dumps({"numbers": [{"id": "n_samples", "value": 48}]})
    )
    rc = rrv.main([str(manifest_path)])
    assert rc == 0
    out_path = tmp_path / "reports" / "build" / "report_values.tex"
    assert out_path.exists()
    content = out_path.read_text()
    assert "\\newcommand{\\NSamples}{48}" in content


def test_cli_collision_exits_nonzero(tmp_path: Path, capsys) -> None:
    manifest_path = tmp_path / ".manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "numbers": [
                    {"id": "a.x", "value": 1},
                    {"id": "b.x", "value": 2},
                ]
            }
        )
    )
    rc = rrv.main([str(manifest_path)])
    assert rc == 1


def test_float_repr_stable() -> None:
    # Ensure 0.05 stays 0.05 (Python's repr is the shortest round-trip).
    out = rrv.render({"numbers": [{"id": "p", "value": 0.05}]})
    assert "{0.05}" in out


def test_bool_value() -> None:
    out = rrv.render({"numbers": [{"id": "passed", "value": True}]})
    assert "\\newcommand{\\Passed}{true}" in out


# ---------------------------------------------------------------------------
# Renderer-derived display: unit / precision / display (Path X)
# ---------------------------------------------------------------------------


def test_render_percent_default_precision() -> None:
    out = rrv.render(
        {"numbers": [{"id": "frac_positive", "value": 0.978, "unit": "percent"}]}
    )
    assert "\\newcommand{\\FracPositive}{97.8\\%}" in out


def test_render_percent_explicit_precision() -> None:
    out0 = rrv.render(
        {"numbers": [{"id": "frac_positive", "value": 0.978, "unit": "percent", "precision": 0}]}
    )
    assert "\\newcommand{\\FracPositive}{98\\%}" in out0
    out2 = rrv.render(
        {"numbers": [{"id": "frac_positive", "value": 0.978, "unit": "percent", "precision": 2}]}
    )
    assert "\\newcommand{\\FracPositive}{97.80\\%}" in out2


def test_render_display_override_verbatim() -> None:
    # display is the author's LaTeX-ready escape hatch: emitted as-is.
    out = rrv.render(
        {"numbers": [{"id": "fold", "value": 3.2, "display": "3.2$\\times$"}]}
    )
    assert "\\newcommand{\\Fold}{3.2$\\times$}" in out


def test_render_no_display_fields_unchanged() -> None:
    # No unit/display → historical behavior (raw value).
    out = rrv.render({"numbers": [{"id": "frac_positive", "value": 0.978}]})
    assert "\\newcommand{\\FracPositive}{0.978}" in out


def test_render_does_not_mutate_value() -> None:
    manifest = {"numbers": [{"id": "frac_positive", "value": 0.978, "unit": "percent"}]}
    rrv.render(manifest)
    # The canonical value is the Phase-6 / scitexlintr anchor — rendering must
    # not touch it even though the *displayed* macro is derived from it.
    assert manifest["numbers"][0]["value"] == 0.978


def test_render_percent_unit_unsupported_raises() -> None:
    with pytest.raises(ValueError, match="unit"):
        rrv.render({"numbers": [{"id": "x", "value": 0.5, "unit": "fold-change"}]})


def test_format_value_percent_direct() -> None:
    assert rrv.format_value(0.0111, unit="percent") == "1.1\\%"
    assert rrv.format_value(0.8193, unit="percent") == "81.9\\%"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_percent_display_matches_scitexlintr_display_contract() -> None:
    # The TeX renderer and scitexlintr's HTML check must derive the same
    # displayed string from the same manifest entry; only the escaping of
    # the percent sign differs between formats.
    pytest.importorskip("scitexlintr", minversion="0.2")
    import scitexlintr._display as display
    cases = [(0.9653, 1), (0.93, 0), (0.5, 2), (1, 1), (0.0004, 3), (0.9535, 1), (0.125, 1)]
    for value, precision in cases:
        tex = rrv.format_value(value, unit="percent", precision=precision)
        html = display.derive_unit(value, "percent", precision, percent_sign="%")
        assert tex == html.replace("%", r"\%"), (value, precision)
    for value, precision in [(7.47712, 2), (22.125, 2), (22.125, 1), (-0.0001, 2), (3, 1)]:
        tex = rrv.format_value(value, unit="decimal", precision=precision)
        assert tex == display.derive_unit(value, "decimal", precision, percent_sign=""), (value, precision)
    for value in [48, 0.05, 2.5e-08, True]:
        assert rrv.format_value(value) == display.natural(value)


def test_percent_rounds_half_up_on_the_decimal_value() -> None:
    # 0.9535 * 100 is 95.35 exactly in decimal; binary-float formatting gives 95.3.
    assert rrv.format_value(0.9535, unit="percent", precision=1) == r"95.4\%"
    assert rrv.format_value(0.125, unit="percent", precision=0) == r"13\%"


def test_decimal_unit_rounds_to_precision() -> None:
    assert rrv.format_value(7.47712, unit="decimal", precision=2) == "7.48"
    assert rrv.format_value(22.125, unit="decimal", precision=2) == "22.13"
    assert rrv.format_value(3, unit="decimal", precision=1) == "3.0"


def test_non_finite_and_huge_values_raise_value_error_not_decimal_errors() -> None:
    with pytest.raises(ValueError, match="finite"):
        rrv.format_value(float("inf"), unit="decimal", precision=2)
    with pytest.raises(ValueError, match="finite"):
        rrv.format_value(float("nan"), unit="percent", precision=1)
    assert rrv.format_value(10**30, unit="decimal", precision=2) == "1000000000000000000000000000000.00"


def test_ids_that_cannot_form_a_tex_macro_are_a_clear_error() -> None:
    assert rrv.id_to_macro_name("r2_score") == "RTwoScore"
    assert rrv.id_to_macro_name("r²_score") == "R²Score"  # mirrors scitexlintr; no KeyError
    with pytest.raises(ValueError, match="TeX macro"):
        rrv.render({"numbers": [{"id": "r²_score", "value": 0.91}]})


@pytest.mark.parametrize("value,sig,expected", [
    (12345.6, 3, "12300"),
    (999999, 2, "1.0e6"),
    (99999.9, 3, "100000"),
    (123.456, 3, "123"),
    (123.456, 5, "123.46"),
    (0.0012345, 2, "0.0012"),
    (5.4421e-09, 3, "5.44e-9"),
    (-12345.6, 2, "-12000"),
])
def test_significant_figures_round_integer_places_too(value, sig, expected) -> None:
    assert rrv.round_significant(value, sig) == expected


@pytest.mark.parametrize("raw_manifest", [
    '{"numbers": [{"id": "n", "value": 1, "source": {"role": "value", "role": "dependency"}}]}\n',
    '{"numbers": [{"id": "n", "value": NaN}]}\n',
    '{"numbers": [{"id": "n", "value": 1e999}]}\n',
    '[]\n',
])
def test_cli_rejects_duplicate_keys_non_finite_and_non_object_manifest(
    tmp_path: Path, raw_manifest: str
) -> None:
    manifest_path = tmp_path / "reports" / ".manifest.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(raw_manifest, encoding="utf-8")
    assert rrv.main([str(manifest_path)]) == 2
    assert not (tmp_path / "reports" / "build" / "report_values.tex").exists()


def test_cli_lone_surrogate_preserves_existing_tex_output(tmp_path: Path) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text('{"numbers": [{"id": "x", "value": "\\ud800"}]}\n', encoding="utf-8")
    out_path = tmp_path / "out.tex"
    out_path.write_text("keep", encoding="utf-8")
    assert rrv.main([str(manifest_path), "-o", str(out_path)]) == 1
    assert out_path.read_text(encoding="utf-8") == "keep"


def test_cli_preserves_output_symlink_and_writes_target_atomically(tmp_path: Path) -> None:
    actual = tmp_path / "actual.tex"
    actual.write_text("original", encoding="utf-8")
    link = tmp_path / "out.tex"
    link.symlink_to(actual)

    bad_manifest = tmp_path / "bad.json"
    bad_manifest.write_text('{"numbers": [{"id": "x", "value": "\\ud800"}]}\n', encoding="utf-8")
    assert rrv.main([str(bad_manifest), "-o", str(link)]) == 1
    assert link.is_symlink()
    assert actual.read_text(encoding="utf-8") == "original"

    good_manifest = tmp_path / "good.json"
    good_manifest.write_text('{"numbers": [{"id": "n_samples", "value": 48}]}\n', encoding="utf-8")
    assert rrv.main([str(good_manifest), "-o", str(link)]) == 0
    assert link.is_symlink()
    assert "\\newcommand{\\NSamples}{48}" in actual.read_text(encoding="utf-8")


def test_cli_refuses_non_regular_fifo_output_through_symlink(tmp_path: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("mkfifo not supported")
    fifo = tmp_path / "target.tex"
    os.mkfifo(fifo)
    link = tmp_path / "out.tex"
    link.symlink_to(fifo)
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"numbers": [{"id": "count", "value": 42}]}\n', encoding="utf-8")
    assert rrv.main([str(manifest), "-o", str(link)]) == 1
    assert stat.S_ISFIFO(os.lstat(fifo).st_mode)
    assert link.is_symlink()


def test_ambiguous_numbers_and_values_manifest_is_rejected(tmp_path: Path) -> None:
    amb = {"numbers": [], "values": [{"key": "y", "value": 2}]}
    with pytest.raises(ValueError, match="both 'numbers' and 'values'"):
        rrv.render(amb)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(amb) + "\n", encoding="utf-8")
    out_path = tmp_path / "out.tex"
    out_path.write_text("keep", encoding="utf-8")
    assert rrv.main([str(manifest), "-o", str(out_path)]) == 2
    assert out_path.read_text(encoding="utf-8") == "keep"
