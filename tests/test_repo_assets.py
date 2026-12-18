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
    assert 'ln -sf "$VENV_BIN/dispatch"' not in text
