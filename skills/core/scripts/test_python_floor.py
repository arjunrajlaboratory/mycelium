"""Shipped code must run on the Python floor (3.10+ in CONTRIBUTING.md, plus 3.9
runtime safety for macOS GUI hosts).

On macOS, GUI hosts (Codex Desktop, etc.) launch hooks under launchd's minimal
PATH where bare ``python3`` resolves to Apple's ``/usr/bin/python3`` (3.9.6).
Shipped hook helpers and scripts under ``skills/`` and ``hooks/`` must therefore
avoid unguarded Python 3.10+ runtime APIs as well as Python 3.11+ aliases.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
# `datetime.UTC` arrived in Python 3.11; `datetime.timezone.utc` works on 3.10/3.9.
UTC_ALIAS_RX = re.compile(r"\bdatetime\.UTC\b|^\s*from\s+datetime\s+import\s+[^\n]*\bUTC\b", re.M)

# Python 3.10+ AST node classes (match/case, except*, PEP 695 type params).
PY310_AST_ATTRS = frozenset({
    "Match",
    "match_case",
    "MatchValue",
    "MatchSingleton",
    "MatchSequence",
    "MatchMapping",
    "MatchClass",
    "MatchStar",
    "MatchAs",
    "MatchOr",
    "TryStar",
    "TypeAlias",
    "TypeVar",
    "ParamSpec",
    "TypeVarTuple",
})

PY310_DATACLASS_KWS = frozenset({"slots", "kw_only", "match_args"})
# Non-hook claim-ledger model intentionally uses Python 3.10 `field(kw_only=True)`
# so older positional Claim/ClaimLedger calls never shift.
NON_HOOK_PY310_FIELD_KW_ALLOWLIST = frozenset({"skills/core/scripts/claim_model.py"})
PY310_TYPING_NAMES = frozenset({
    "Concatenate",
    "LiteralString",
    "Never",
    "NotRequired",
    "ParamSpec",
    "Required",
    "Self",
    "TypeAlias",
    "TypeGuard",
})
_TYPE_ALIAS_CONTAINERS = frozenset({
    "Annotated",
    "Callable",
    "ClassVar",
    "Final",
    "Iterable",
    "Iterator",
    "Mapping",
    "Optional",
    "Sequence",
    "Union",
    "dict",
    "frozenset",
    "list",
    "set",
    "tuple",
    "type",
})
_TYPE_ALIAS_ATOMS = frozenset({"Any", "Path", "bool", "bytes", "float", "int", "object", "str"})


def _shipped_sources() -> list[Path]:
    paths: list[Path] = []
    for root in ("skills", "hooks", "tools"):
        for path in (PLUGIN_ROOT / root).rglob("*"):
            if path.suffix in {".py", ".sh"} and "__pycache__" not in path.parts:
                if path.name != Path(__file__).name:
                    paths.append(path)
    return paths


def _shipped_runtime_py() -> list[Path]:
    paths: list[Path] = []
    for root in ("skills", "hooks"):
        base = PLUGIN_ROOT / root
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts or "templates" in path.parts:
                continue
            if path.name.startswith("test_") or path.name == "conftest.py":
                continue
            paths.append(path)
    return paths


def _has_future_annotations(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )


def _node_inside_import_error_try(parents: dict[ast.AST, ast.AST], node: ast.AST) -> bool:
    cur: ast.AST | None = node
    while cur is not None:
        parent = parents.get(cur)
        if isinstance(parent, ast.Try) and cur in parent.body:
            for handler in parent.handlers:
                if handler.type is None:
                    return True
                names = [
                    sub.id
                    for sub in ast.walk(handler.type)
                    if isinstance(sub, ast.Name)
                ]
                if any(name in {"ImportError", "ModuleNotFoundError", "Exception"} for name in names):
                    return True
        cur = parent
    return False


def _node_inside_type_checking(parents: dict[ast.AST, ast.AST], node: ast.AST) -> bool:
    cur: ast.AST | None = node
    while cur is not None:
        parent = parents.get(cur)
        if isinstance(parent, ast.If) and cur in parent.body:
            test = parent.test
            if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
                return True
            if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
                return True
        cur = parent
    return False


def _expr_has_bitor(expr: ast.AST) -> bool:
    return any(
        isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr)
        for sub in ast.walk(expr)
    )


def _looks_like_runtime_type_alias(value: ast.AST) -> bool:
    if isinstance(value, ast.Subscript):
        base = value.value
        base_name = (
            base.id
            if isinstance(base, ast.Name)
            else (base.attr if isinstance(base, ast.Attribute) else "")
        )
        return base_name in _TYPE_ALIAS_CONTAINERS and _expr_has_bitor(value)
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.BitOr):
        for side in (value.left, value.right):
            if isinstance(side, ast.Constant) and side.value is None:
                return True
            if isinstance(side, ast.Name) and side.id in _TYPE_ALIAS_ATOMS:
                return True
            if isinstance(side, ast.Attribute) and side.attr == "PathLike":
                return True
    return False


def _collect_py39_offenders(path: Path) -> list[str]:
    rel = path.relative_to(PLUGIN_ROOT).as_posix()
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(text, filename=str(path), feature_version=(3, 9))
    except SyntaxError as exc:
        return [f"{rel}:{exc.lineno or 1}: Python 3.10+ syntax not valid on 3.9 ({exc.msg})"]

    has_future = _has_future_annotations(tree)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    ast_aliases = {"ast"}
    enum_aliases = {"enum"}
    itertools_aliases = {"itertools"}
    sys_aliases = {"sys"}
    contextlib_aliases = {"contextlib"}
    realpath_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name
                if alias.name == "ast":
                    ast_aliases.add(bound)
                elif alias.name == "enum":
                    enum_aliases.add(bound)
                elif alias.name == "itertools":
                    itertools_aliases.add(bound)
                elif alias.name == "sys":
                    sys_aliases.add(bound)
                elif alias.name == "contextlib":
                    contextlib_aliases.add(bound)
        elif isinstance(node, ast.ImportFrom) and node.module in {"os.path", "posixpath"}:
            for alias in node.names:
                if alias.name == "realpath":
                    realpath_aliases.add(alias.asname or alias.name)

    offenders: list[str] = []

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in ast_aliases
            and node.attr in PY310_AST_ATTRS
        ):
            offenders.append(f"{rel}:{node.lineno}: unguarded {node.value.id}.{node.attr} (use getattr)")
        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "zip"
                and any(kw.arg == "strict" for kw in node.keywords)
            ):
                offenders.append(f"{rel}:{node.lineno}: zip(..., strict=...) requires Python 3.10+")
            if (
                (
                    (isinstance(node.func, ast.Attribute) and node.func.attr == "realpath")
                    or (isinstance(node.func, ast.Name) and node.func.id in realpath_aliases)
                )
                and any(kw.arg == "strict" for kw in node.keywords)
            ):
                offenders.append(f"{rel}:{node.lineno}: realpath(..., strict=...) requires Python 3.10+")
            if (
                isinstance(node.func, ast.Name)
                and node.func.id in {"isinstance", "issubclass"}
                and len(node.args) >= 2
                and _expr_has_bitor(node.args[1])
            ):
                offenders.append(
                    f"{rel}:{node.lineno}: {node.func.id}(..., X | Y) requires Python 3.10+"
                )
            fn_name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
            )
            bad_dc = {kw.arg for kw in node.keywords if kw.arg in PY310_DATACLASS_KWS}
            if fn_name == "dataclass" and bad_dc:
                offenders.append(
                    f"{rel}:{node.lineno}: dataclass({', '.join(sorted(bad_dc))}) requires Python 3.10+"
                )
            if (
                fn_name == "field"
                and any(kw.arg == "kw_only" for kw in node.keywords)
                and rel not in NON_HOOK_PY310_FIELD_KW_ALLOWLIST
            ):
                offenders.append(f"{rel}:{node.lineno}: field(kw_only=...) requires Python 3.10+")
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "tomllib" and not _node_inside_import_error_try(parents, node):
                    offenders.append(f"{rel}:{node.lineno}: unguarded import tomllib (Python 3.11+)")
        if isinstance(node, ast.ImportFrom):
            if node.module == "ast":
                bad_ast = [a.name for a in node.names if a.name in PY310_AST_ATTRS]
                if bad_ast and not _node_inside_import_error_try(parents, node):
                    offenders.append(
                        f"{rel}:{node.lineno}: unguarded from ast import {','.join(bad_ast)}"
                    )
            if node.module == "tomllib" and not _node_inside_import_error_try(parents, node):
                offenders.append(f"{rel}:{node.lineno}: unguarded from tomllib import (Python 3.11+)")
            if node.module == "enum" and any(a.name == "StrEnum" for a in node.names):
                offenders.append(f"{rel}:{node.lineno}: enum.StrEnum requires Python 3.11+")
            if node.module == "itertools" and any(a.name in {"pairwise", "batched"} for a in node.names):
                offenders.append(f"{rel}:{node.lineno}: itertools.pairwise/batched requires Python 3.10+")
            if node.module == "contextlib" and any(a.name == "chdir" for a in node.names):
                offenders.append(f"{rel}:{node.lineno}: contextlib.chdir requires Python 3.11+")
            if node.module == "typing" and not _node_inside_type_checking(parents, node):
                bad_typing = [a.name for a in node.names if a.name in PY310_TYPING_NAMES]
                if bad_typing and not _node_inside_import_error_try(parents, node):
                    offenders.append(
                        f"{rel}:{node.lineno}: typing.{','.join(bad_typing)} requires Python 3.10+"
                    )
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in enum_aliases and node.attr == "StrEnum":
                offenders.append(f"{rel}:{node.lineno}: enum.StrEnum requires Python 3.11+")
            if node.value.id in itertools_aliases and node.attr in {"pairwise", "batched"}:
                offenders.append(f"{rel}:{node.lineno}: itertools.{node.attr} requires Python 3.10+")
            if node.value.id in sys_aliases and node.attr == "stdlib_module_names":
                offenders.append(f"{rel}:{node.lineno}: sys.stdlib_module_names requires Python 3.10+")
            if node.value.id in contextlib_aliases and node.attr == "chdir":
                offenders.append(f"{rel}:{node.lineno}: contextlib.chdir requires Python 3.11+")
        if not has_future and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arg_nodes = list(node.args.posonlyargs + node.args.args + node.args.kwonlyargs)
            if node.args.vararg is not None:
                arg_nodes.append(node.args.vararg)
            if node.args.kwarg is not None:
                arg_nodes.append(node.args.kwarg)
            anns = [a.annotation for a in arg_nodes if a.annotation is not None]
            if node.returns is not None:
                anns.append(node.returns)
            for ann in anns:
                if _expr_has_bitor(ann):
                    offenders.append(
                        f"{rel}:{ann.lineno}: X | Y annotation without `from __future__ import annotations`"
                    )
                    break
        if not has_future and isinstance(node, ast.AnnAssign) and node.annotation is not None:
            if _expr_has_bitor(node.annotation):
                offenders.append(
                    f"{rel}:{node.annotation.lineno}: X | Y annotation without `from __future__ import annotations`"
                )

    # Module-level type alias assignments like `_Alias = tuple[str, str | None]`
    # or `PathLike = str | os.PathLike` execute at runtime even with
    # `from __future__ import annotations`.
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and _looks_like_runtime_type_alias(stmt.value):
            offenders.append(
                f"{rel}:{stmt.lineno}: runtime PEP 604 `X | Y` inside type alias assignment"
            )
    return offenders


def test_shipped_code_avoids_python_311_utc_alias() -> None:
    offenders = [
        f"{path.relative_to(PLUGIN_ROOT)}:{text.count(chr(10), 0, match.start()) + 1}"
        for path in _shipped_sources()
        for text in [path.read_text(encoding="utf-8", errors="replace")]
        for match in UTC_ALIAS_RX.finditer(text)
    ]
    assert offenders == [], f"use datetime.timezone.utc (3.10 floor): {offenders}"


def test_shipped_code_avoids_python_310_runtime_apis() -> None:
    offenders: list[str] = []
    for path in _shipped_runtime_py():
        offenders.extend(_collect_py39_offenders(path))
    assert offenders == [], (
        "Shipped scripts must run on macOS /usr/bin/python3 (3.9.6) as well as 3.10+: "
        + "; ".join(offenders)
    )
