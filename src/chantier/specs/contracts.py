"""AST-based contract inspection, prompt context generation, and inter-spec linting.

Helps implementing agents respect existing code interfaces and naming conventions
without spending dozens of turns discovering them, and catches contract mismatches
(e.g. a spec calling ``R_LLMProvider.complete_json`` when the existing port only
defines ``complete`` and ``stream``) before or during execution.
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from chantier.specs.parser import BACKTICKED, _outside_fences, parse_spec

SKIP_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".import_linter_cache",
    "node_modules",
    "dist",
    "build",
})

_FILE_EXTENSIONS = frozenset({
    "py", "pyi", "md", "json", "yaml", "yml", "toml", "ini", "cfg", "txt",
    "sql", "db", "lock", "ts", "tsx", "js", "jsx", "svelte", "css", "html",
    "sh", "env", "csv", "xml", "log",
})

_CLOSED_BASE_NAMES = frozenset({"Protocol", "ABC", "object", "Generic"})
_DDD_PREFIXES = ("A_", "C_", "E_", "DE_", "P_", "R_", "RM_", "DB_", "UI_")

_CLASS_NAME_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\b")
_MEMBER_CALL_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\.([a-zA-Z_][A-Za-z0-9_]*)\b")


@dataclass(frozen=True)
class ClassContract:
    """Public interface summary of a Python class extracted via AST."""

    name: str
    path: str
    bases: tuple[str, ...]
    members: frozenset[str]
    signatures: tuple[str, ...]
    closed_interface: bool


@dataclass(frozen=True)
class ContractMismatch:
    """A spec reference to a member that does not exist on an out-of-scope class."""

    symbol: str
    member: str
    defined_in: str
    available_members: tuple[str, ...]


@dataclass(frozen=True)
class NamingAliasIssue:
    """A spec reference to an unprefixed name when a DDD-prefixed symbol exists."""

    referenced: str
    canonical: str
    defined_in: str


def extract_symbol_refs(spec_text: str) -> tuple[set[str], set[tuple[str, str]]]:
    """Return ``(referenced_classes, referenced_member_pairs)`` found in a spec.

    Only inspects backticked tokens outside fenced code blocks so prose examples
    and Mermaid labels do not generate spurious member-call pairs.
    """
    classes: set[str] = set()
    members: set[tuple[str, str]] = set()
    for _, line in _outside_fences(spec_text):
        for token in BACKTICKED.findall(line):
            cleaned = token.strip()
            if not cleaned or "/" in cleaned:
                continue
            for m in _MEMBER_CALL_RE.finditer(cleaned):
                cls_name, attr = m.group(1), m.group(2)
                if attr.lower() in _FILE_EXTENSIONS:
                    continue
                classes.add(cls_name)
                members.add((cls_name, attr))
            for m in _CLASS_NAME_RE.finditer(cleaned):
                cls_name = m.group(1)
                if len(cls_name) > 1:
                    classes.add(cls_name)
    return classes, members


def index_python_contracts(root: Path, *, exclude_tests: bool = True) -> dict[str, ClassContract]:
    """Index top-level Python class interfaces under ``root`` using stdlib AST."""
    if not root.is_dir():
        return {}
    raw: dict[str, tuple[str, tuple[str, ...], set[str], list[str]]] = {}
    resolved_root = root.resolve()
    for current, dirnames, filenames in os.walk(resolved_root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS and not (exclude_tests and d in ("tests", "test"))
        )
        cur_path = Path(current)
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            file_path = cur_path / filename
            rel = file_path.relative_to(resolved_root).as_posix()
            try:
                source = file_path.read_text(encoding="utf-8", errors="replace")
                tree = ast.parse(source, filename=rel)
            except (OSError, SyntaxError):
                continue
            for node in tree.body:
                if not isinstance(node, ast.ClassDef):
                    continue
                bases = tuple(_base_name(b) for b in node.bases if _base_name(b))
                members, sigs = _extract_class_body(node, bases)
                # Prefer first definition outside tests; keep deterministic order.
                raw.setdefault(node.name, (rel, bases, members, sigs))

    resolved: dict[str, ClassContract] = {}
    for name, (rel, bases, own_members, sigs) in raw.items():
        all_members, closed = _resolve_inheritance(name, raw, seen=set())
        resolved[name] = ClassContract(
            name=name,
            path=rel,
            bases=bases,
            members=frozenset(all_members),
            signatures=tuple(sigs),
            closed_interface=closed,
        )
    return resolved


def find_contract_mismatches(
    spec_text: str,
    contracts: Mapping[str, ClassContract],
    *,
    scope_paths: tuple[str, ...] = (),
) -> list[ContractMismatch]:
    """Find ``Class.member`` references in ``spec_text`` missing on out-of-scope classes."""
    _, member_refs = extract_symbol_refs(spec_text)
    mismatches: list[ContractMismatch] = []
    for cls_name, member in sorted(member_refs):
        if member.startswith("_"):
            continue
        contract = contracts.get(cls_name)
        if contract is None or not contract.closed_interface:
            continue
        if _path_in_scope(contract.path, scope_paths):
            continue
        if member not in contract.members:
            public = tuple(sorted(m for m in contract.members if not m.startswith("_")))
            mismatches.append(
                ContractMismatch(
                    symbol=cls_name,
                    member=member,
                    defined_in=contract.path,
                    available_members=public,
                )
            )
    return mismatches


def find_naming_alias_issues(
    spec_text: str,
    contracts: Mapping[str, ClassContract],
    *,
    scope_paths: tuple[str, ...] = (),
) -> list[NamingAliasIssue]:
    """Detect unprefixed names (e.g. ``ProofreadSession``) when ``A_ProofreadSession`` exists."""
    classes, _ = extract_symbol_refs(spec_text)
    issues: list[NamingAliasIssue] = []
    for name in sorted(classes):
        if name in contracts or name.startswith(_DDD_PREFIXES):
            continue
        for prefix in _DDD_PREFIXES:
            candidate = contracts.get(prefix + name)
            if candidate is not None and not _path_in_scope(candidate.path, scope_paths):
                issues.append(
                    NamingAliasIssue(
                        referenced=name,
                        canonical=candidate.name,
                        defined_in=candidate.path,
                    )
                )
                break
    return issues


def build_contract_context(
    worktree: Path,
    spec_text: str,
    *,
    scope_paths: tuple[str, ...] = (),
    max_chars: int = 4500,
) -> str:
    """Build a compact prompt section summarizing existing referenced contracts and mismatches."""
    contracts = index_python_contracts(worktree)
    if not contracts:
        return ""
    classes, _ = extract_symbol_refs(spec_text)
    mismatches = find_contract_mismatches(spec_text, contracts, scope_paths=scope_paths)
    aliases = find_naming_alias_issues(spec_text, contracts, scope_paths=scope_paths)

    matched_names = {c for c in classes if c in contracts}
    matched_names.update(a.canonical for a in aliases)
    if not matched_names and not mismatches:
        return ""

    blocks: list[str] = []
    if mismatches or aliases:
        warn_lines = ["Contract mismatches detected against existing out-of-scope code:"]
        for mm in mismatches:
            avail = ", ".join(f"`{m}`" for m in mm.available_members) or "(no public members)"
            warn_lines.append(
                f"- Spec references `{mm.symbol}.{mm.member}`, but `{mm.defined_in}` (outside this spec's write scope) "
                f"defines `{mm.symbol}` with: {avail}. Do NOT modify `{mm.defined_in}`; adapt your in-scope code to "
                f"the existing interface or mark the affected checkbox `NOT DONE: spec disagrees with code: <reason>`."
            )
        for alias in aliases:
            warn_lines.append(
                f"- Spec mentions `{alias.referenced}`, but the codebase defines `{alias.canonical}` "
                f"in `{alias.defined_in}`. Use the exact canonical name `{alias.canonical}`."
            )
        blocks.append("\n".join(warn_lines))

    mismatch_syms = {mm.symbol for mm in mismatches} | {a.canonical for a in aliases}
    ordered = sorted(
        matched_names,
        key=lambda n: (
            0 if n in mismatch_syms else 1,
            0 if not _path_in_scope(contracts[n].path, scope_paths) else 1,
            contracts[n].path,
            n,
        ),
    )

    sig_header = "Existing interfaces referenced by this spec (source of truth; do not guess signatures):"
    sig_lines = [sig_header]
    budget = max_chars - sum(len(b) for b in blocks) - len(sig_header) - 40
    included = 0
    for name in ordered:
        contract = contracts[name]
        entry = f"- `{contract.path}`:\n  " + "\n  ".join(contract.signatures)
        if budget - len(entry) - 1 < 0:
            if included == 0:
                sig_lines.append(entry[: max(200, budget)])
                included += 1
            break
        sig_lines.append(entry)
        budget -= len(entry) + 1
        included += 1

    if included:
        blocks.append("\n".join(sig_lines))
    return "\n\n" + "\n\n".join(blocks) + "\n"


def lint_spec_contracts(
    specs: Mapping[str, str],
    contracts: Mapping[str, ClassContract] | None = None,
) -> list[str]:
    """Check a set of specs for contract mismatches against existing code and peer specs.

    Returns a deterministic list of human-readable warning/error strings.
    """
    issues: list[str] = []
    code_contracts = contracts or {}

    parsed = {stem: parse_spec(stem, text) for stem, text in specs.items()}
    refs_by_spec = {stem: extract_symbol_refs(text) for stem, text in specs.items()}

    # Build a map of symbol -> methods explicitly mentioned in each spec (for greenfield plans).
    declared_methods_by_spec: dict[str, dict[str, set[str]]] = {}
    for stem, (_, member_refs) in refs_by_spec.items():
        by_cls: dict[str, set[str]] = {}
        for cls_name, member in member_refs:
            if not member.startswith("_"):
                by_cls.setdefault(cls_name, set()).add(member)
        declared_methods_by_spec[stem] = by_cls

    for stem in sorted(specs):
        text = specs[stem]
        doc = parsed[stem]
        for mm in find_contract_mismatches(text, code_contracts, scope_paths=doc.scope_paths):
            avail = ", ".join(mm.available_members) or "none"
            issues.append(
                f"{stem}: references `{mm.symbol}.{mm.member}` but `{mm.defined_in}` "
                f"(out of scope) defines `{mm.symbol}` with: {avail}"
            )
        reported_aliases: set[str] = set()
        for alias in find_naming_alias_issues(text, code_contracts, scope_paths=doc.scope_paths):
            reported_aliases.add(alias.referenced)
            issues.append(
                f"{stem}: references `{alias.referenced}` but codebase defines "
                f"`{alias.canonical}` in `{alias.defined_in}`"
            )

        # Inter-spec check for symbols not yet in code: if dependency specs declare explicit
        # methods on a class/port `X` (e.g. `R_LLMProvider.complete`), flag when a consumer
        # spec calls `X.other_method` not mentioned anywhere in its transitive dependencies.
        dep_stems = _transitive_deps(stem, parsed)
        if not dep_stems:
            continue
        dep_classes: set[str] = set()
        dep_methods: dict[str, set[str]] = {}
        dep_text_joined = "\n".join(specs[d] for d in dep_stems if d in specs)
        for d in dep_stems:
            if d in refs_by_spec:
                dep_classes.update(refs_by_spec[d][0])
            for cls_name, meths in declared_methods_by_spec.get(d, {}).items():
                dep_methods.setdefault(cls_name, set()).update(meths)

        spec_classes, spec_members = refs_by_spec[stem]
        for cls_name, member in sorted(spec_members):
            if member.startswith("_") or cls_name in code_contracts:
                continue
            declared = dep_methods.get(cls_name)
            if not declared or member in declared:
                continue
            if re.search(rf"\b{re.escape(member)}\b", dep_text_joined):
                continue
            issues.append(
                f"{stem}: calls `{cls_name}.{member}` which is not declared in its dependency specs "
                f"(declared on `{cls_name}`: {', '.join(sorted(declared))})"
            )

        for name in sorted(spec_classes):
            if name in reported_aliases or name in code_contracts or name in dep_classes:
                continue
            if name.startswith(_DDD_PREFIXES):
                continue
            for prefix in _DDD_PREFIXES:
                canonical = prefix + name
                if canonical in dep_classes:
                    issues.append(
                        f"{stem}: references `{name}` but dependency specs use canonical name `{canonical}`"
                    )
                    break

    return issues


def _transitive_deps(stem: str, parsed: Mapping[str, object]) -> set[str]:
    visited: set[str] = set()
    stack = list(getattr(parsed[stem], "depends_on", ()))
    while stack:
        dep = stack.pop()
        if dep in visited:
            continue
        visited.add(dep)
        if dep in parsed:
            stack.extend(getattr(parsed[dep], "depends_on", ()))
    return visited


def _base_name(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if isinstance(expr, ast.Subscript):
        return _base_name(expr.value)
    return ""


def _extract_class_body(node: ast.ClassDef, bases: tuple[str, ...]) -> tuple[set[str], list[str]]:
    members: set[str] = set()
    header = f"class {node.name}({', '.join(bases)}):" if bases else f"class {node.name}:"
    sigs: list[str] = [header]
    fields: list[str] = []

    for stmt in node.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            members.add(stmt.name)
            if stmt.name.startswith("_") and stmt.name != "__init__":
                continue
            deco = _decorator_prefix(stmt.decorator_list)
            prefix = "async def " if isinstance(stmt, ast.AsyncFunctionDef) else "def "
            args_str = ast.unparse(stmt.args)
            ret = f" -> {ast.unparse(stmt.returns)}" if stmt.returns is not None else ""
            sigs.append(f"  {deco}{prefix}{stmt.name}({args_str}){ret}")
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            fname = stmt.target.id
            members.add(fname)
            if not fname.startswith("_"):
                ann = ast.unparse(stmt.annotation)
                fields.append(f"{fname}: {ann}")
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    members.add(target.id)
                    if not target.id.startswith("_"):
                        fields.append(target.id)

    if fields:
        sigs.insert(1, "  fields: " + ", ".join(fields[:12]) + (" ..." if len(fields) > 12 else ""))
    return members, sigs


def _decorator_prefix(decorators: list[ast.expr]) -> str:
    tags = []
    for dec in decorators:
        name = _base_name(dec)
        if name in ("classmethod", "staticmethod", "property"):
            tags.append(f"@{name} ")
    return "".join(tags)


def _resolve_inheritance(
    name: str,
    raw: Mapping[str, tuple[str, tuple[str, ...], set[str], list[str]]],
    *,
    seen: set[str],
) -> tuple[set[str], bool]:
    if name in seen or name not in raw:
        return set(), True
    seen.add(name)
    _, bases, own_members, _ = raw[name]
    members = set(own_members)
    closed = True
    for base in bases:
        if base in _CLOSED_BASE_NAMES:
            continue
        if base in raw:
            parent_members, parent_closed = _resolve_inheritance(base, raw, seen=seen)
            members.update(parent_members)
            closed = closed and parent_closed
        else:
            closed = False
    return members, closed


def _path_in_scope(rel_path: str, scope_paths: tuple[str, ...]) -> bool:
    if not scope_paths:
        return False
    norm = PurePosixPath(rel_path).as_posix().lstrip("./")
    for pattern in scope_paths:
        pat = pattern.strip().lstrip("./")
        if not pat:
            continue
        if norm == pat.rstrip("/") or norm.startswith(pat.rstrip("/") + "/"):
            return True
    return False
