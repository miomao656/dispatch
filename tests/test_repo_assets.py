"""The repo's agent setup and logo are part of the product; keep them present and wired."""
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_logo_files_are_valid_and_referenced():
    for name in ("logo-light.svg", "logo-dark.svg"):
        path = ROOT / "assets" / name
        assert path.is_file(), name
        tree = ET.parse(path)
        assert tree.getroot().tag.endswith("svg")
    readme = (ROOT / "README.md").read_text()
    assert "assets/logo-light.svg" in readme and "assets/logo-dark.svg" in readme
    assert "prefers-color-scheme: dark" in readme


def test_agents_md_documents_the_working_rules():
    text = (ROOT / "AGENTS.md").read_text()
    for needle in ("Non-negotiables", "USE-CASES.md", "python -m pytest", "Traps already paid for"):
        assert needle in text, needle


def test_agents_tree_is_complete():
    rules = sorted((ROOT / ".agents" / "rules").glob("*.md"))
    commands = sorted((ROOT / ".agents" / "commands").glob("*.md"))
    skill = ROOT / ".agents" / "skills" / "build-validation" / "SKILL.md"
    assert len(rules) >= 4 and len(commands) >= 4
    assert skill.is_file()
    skill_text = skill.read_text()
    assert skill_text.startswith("---\nname: build-validation")
    for command in commands:
        head = command.read_text().split("---\n")[1]
        assert "name:" in head and "description:" in head, command.name
    assert ".agents" in (ROOT / ".agents" / "README.md").read_text()


def test_bootstrap_installs_the_repo_skill():
    text = (ROOT / "bootstrap.sh").read_text()
    assert ".agents/skills/build-validation/SKILL.md" in text
    assert "~/.dsh/skills" not in text


def test_bootstrap_wraps_the_cli_with_the_client_env():
    text = (ROOT / "bootstrap.sh").read_text()
    assert 'cat > "$HOME/.local/bin/dispatch" <<CLI' in text
    assert 'exec "$VENV_BIN/dispatch" "\\$@"' in text
    assert 'exec "$VENV_BIN/python" -m dispatch.mcp "\\$@"' in text
    assert 'ln -sf "$VENV_BIN/dispatch"' not in text


def test_version_240_and_followup_docs():
    import ast
    import re

    from dispatch import __version__

    assert __version__ == "2.4.0"
    assert 'version = "2.4.0"' in (ROOT / "pyproject.toml").read_text()
    readme = (ROOT / "README.md").read_text()
    use_cases = (ROOT / "USE-CASES.md").read_text()
    changelog = (ROOT / "CHANGELOG.md").read_text()
    assert "90 use cases" in readme and "## [2.4.0]" in changelog
    for needle in ("service_health_interval", "preflight", "ack_cancel", "--service",
                   "dispatch_jobs_with_services", "memory_mb", "generation"):
        assert needle in readme, needle
    assert "second retry lease" in use_cases
    assert "image-default users/capabilities" in use_cases
    section = use_cases.split("## 7. dispatch 2.4.0 follow-up contracts", 1)[1]
    section = section.split("## 8.", 1)[0]
    named = re.findall(r"`(test_[A-Za-z0-9_]+)`", section)
    assert named
    names = set()
    for path in (ROOT / "tests").glob("test_*.py"):
        tree = ast.parse(path.read_text())
        names.update(node.name for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    assert not [name for name in named if name not in names]
