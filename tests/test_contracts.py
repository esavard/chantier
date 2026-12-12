"""Tests for AST contract extraction, prompt injection, plan verification, and spec linting."""

from __future__ import annotations

from pathlib import Path

from chantier.adapters.config_yaml import FactoryConfig, PromptLibrary
from chantier.application.verification import verify
from chantier.cli.main import main
from chantier.domain.model import Phase, ProjectSettings, Ticket, TicketKind
from chantier.specs import (
    build_contract_context,
    find_contract_mismatches,
    find_naming_alias_issues,
    index_python_contracts,
    lint_spec_contracts,
)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_index_contracts_and_detect_out_of_scope_mismatches(tmp_path: Path):
    _write(
        tmp_path / "src" / "app" / "ports" / "providers.py",
        """from typing import Iterator, Protocol

class R_LLMProvider(Protocol):
    def complete(self, prompt: str, *, temperature: float = 0.0) -> str: ...
    def stream(self, prompt: str) -> Iterator[str]: ...
""",
    )
    _write(
        tmp_path / "src" / "app" / "domain" / "session.py",
        """from dataclasses import dataclass

class BaseAgg:
    def record_event(self, ev: object) -> None: ...

@dataclass
class A_ProofreadSession(BaseAgg):
    session_id: str

    @classmethod
    def create(cls, session_id: str) -> "A_ProofreadSession": ...
""",
    )
    _write(
        tmp_path / "src" / "app" / "external.py",
        """class ExternalThing(SomeThirdPartyBase):
    def local_only(self) -> None: ...
""",
    )
    # Test files must be ignored by default
    _write(tmp_path / "tests" / "test_fake.py", "class FakeHelper:\n    pass\n")

    contracts = index_python_contracts(tmp_path)
    assert "R_LLMProvider" in contracts
    assert "A_ProofreadSession" in contracts
    assert "FakeHelper" not in contracts
    assert "record_event" in contracts["A_ProofreadSession"].members
    assert contracts["R_LLMProvider"].closed_interface is True
    assert contracts["ExternalThing"].closed_interface is False

    spec_text = (
        "# spec_014\n\n"
        "## 2. Context\n"
        "**Relevant modules/paths:** `src/app/commands/proofread.py`\n\n"
        "## 4. Requirements\n"
        "- [ ] Calls `R_LLMProvider.complete_json(...)` and `A_ProofreadSession.create(...)` "
        "and `A_ProofreadSession.record_event(...)` and `ExternalThing.dynamic_method()`.\n"
        "- [ ] Mentions `ProofreadSession` without prefix.\n"
    )

    mismatches = find_contract_mismatches(
        spec_text, contracts, scope_paths=("src/app/commands/proofread.py",)
    )
    assert len(mismatches) == 1
    assert mismatches[0].symbol == "R_LLMProvider"
    assert mismatches[0].member == "complete_json"
    assert mismatches[0].available_members == ("complete", "stream")

    # If the defining file IS in scope, adding a new method is NOT a mismatch.
    assert find_contract_mismatches(
        spec_text, contracts, scope_paths=("src/app/ports/providers.py",)
    ) == []

    aliases = find_naming_alias_issues(
        spec_text, contracts, scope_paths=("src/app/commands/proofread.py",)
    )
    assert len(aliases) == 1
    assert aliases[0].referenced == "ProofreadSession"
    assert aliases[0].canonical == "A_ProofreadSession"


def test_build_contract_context_and_prompt_injection(tmp_path: Path):
    _write(
        tmp_path / "src" / "ports" / "providers.py",
        """from typing import Protocol

class R_LLMProvider(Protocol):
    def complete(self, prompt: str) -> str: ...
""",
    )
    spec_rel = "docs/specs/spec_014.md"
    spec_text = (
        "# spec_014\n\n"
        "## 2. Context\n"
        "**Relevant modules/paths:** `src/commands/proofread.py`\n\n"
        "## 4. Requirements\n"
        "- [ ] Use `R_LLMProvider.complete_json(...)`.\n"
    )
    _write(tmp_path / spec_rel, spec_text)

    ctx = build_contract_context(tmp_path, spec_text, scope_paths=("src/commands/proofread.py",))
    assert "Contract mismatches detected" in ctx
    assert "`R_LLMProvider.complete_json`" in ctx
    assert "def complete(self, prompt: str) -> str" in ctx

    settings = ProjectSettings(name="demo", repo=str(tmp_path))
    config = FactoryConfig(home=tmp_path / ".chantier", projects={"demo": settings})
    prompts = PromptLibrary(config, workspace=None)
    ticket = Ticket(
        id="demo/spec_014",
        project="demo",
        kind=TicketKind.IMPLEMENT,
        title="Proofread",
        spec_path=spec_rel,
    )
    rendered = prompts(ticket, Phase.IMPLEMENT, tmp_path)
    assert "Contract mismatches detected" in rendered
    assert "def complete(self, prompt: str) -> str" in rendered
    assert "{contracts_section}" not in rendered


def test_lint_spec_contracts_greenfield_inter_spec_drift():
    spec_002 = (
        "# spec_002_ports\n\n"
        "## 2. Context\n"
        "**Depends on:** none\n"
        "**Relevant modules/paths:** `src/ports/providers.py`\n\n"
        "## 4. Requirements\n"
        "- [ ] Define `R_LLMProvider` with `R_LLMProvider.complete(...)` and `R_LLMProvider.stream(...)`.\n"
        "- [ ] Define `A_ProofreadSession`.\n"
    )
    spec_014 = (
        "# spec_014_proofread\n\n"
        "## 2. Context\n"
        "**Depends on:** spec_002_ports\n"
        "**Relevant modules/paths:** `src/commands/proofread.py`\n\n"
        "## 4. Requirements\n"
        "- [ ] Call `R_LLMProvider.complete_json(...)` to populate `ProofreadSession`.\n"
    )

    issues = lint_spec_contracts(
        {"spec_002_ports": spec_002, "spec_014_proofread": spec_014},
        contracts={},
    )
    assert any("R_LLMProvider.complete_json" in item for item in issues)
    assert any("ProofreadSession" in item and "A_ProofreadSession" in item for item in issues)


def test_verify_plan_warns_on_inter_spec_contract_drift(tmp_path: Path):
    _write(tmp_path / "docs" / "blueprint.md", "# Blueprint\n")
    _write(
        tmp_path / "docs" / "specs" / "spec_001_ports.md",
        "# spec_001_ports\n\n**Depends on:** none\n**Relevant modules/paths:** `src/ports.py`\n\n"
        "- [ ] Define `R_Repo` with `R_Repo.save_session(...)`.\n",
    )
    _write(
        tmp_path / "docs" / "specs" / "spec_002_cmd.md",
        "# spec_002_cmd\n\n**Depends on:** spec_001_ports\n**Relevant modules/paths:** `src/cmd.py`\n\n"
        "- [ ] Call `R_Repo.save(...)`.\n",
    )

    class _FakeWorkspace:
        def changed_files(self, worktree: Path, base: str) -> list[str]:
            return ["docs/specs/spec_001_ports.md", "docs/specs/spec_002_cmd.md"]

        def read_file(self, worktree: Path, rel: str) -> str | None:
            p = worktree / rel
            return p.read_text(encoding="utf-8") if p.is_file() else None

    class _NoopRunner:
        def run(self, command: str, cwd: Path, timeout_s: int) -> tuple[int, str]:
            return 0, ""

    ticket = Ticket(
        id="demo/plan",
        project="demo",
        kind=TicketKind.PLAN,
        title="Plan",
        spec_path="docs/blueprint.md",
    )
    settings = ProjectSettings(name="demo", repo=str(tmp_path))
    verdict = verify(ticket, settings, _FakeWorkspace(), _NoopRunner(), tmp_path)
    assert verdict.ok
    assert any("R_Repo.save" in w for w in verdict.warnings)


def test_cli_lint_specs_detects_mismatches_and_passes_clean_repo(tmp_path: Path, capsys):
    repo = tmp_path / "repo"
    _write(
        repo / "src" / "ports" / "repo.py",
        "from typing import Protocol\n\nclass R_ProofreadRepo(Protocol):\n"
        "    def save_session(self, data: dict) -> None: ...\n",
    )
    spec = repo / "docs" / "specs" / "spec_001_cmd.md"
    _write(
        spec,
        "# spec_001_cmd\n\n**Depends on:** none\n**Relevant modules/paths:** `src/cmd.py`\n\n"
        "- [ ] Persist via `R_ProofreadRepo.save(...)`.\n",
    )

    assert main(["lint-specs", str(repo)]) == 1
    out = capsys.readouterr().out
    assert "R_ProofreadRepo.save" in out
    assert "save_session" in out

    # Fix the spec -> lint-specs returns 0
    _write(
        spec,
        "# spec_001_cmd\n\n**Depends on:** none\n**Relevant modules/paths:** `src/cmd.py`\n\n"
        "- [ ] Persist via `R_ProofreadRepo.save_session(...)`.\n",
    )
    assert main(["lint-specs", str(repo)]) == 0
    assert "OK" in capsys.readouterr().out
