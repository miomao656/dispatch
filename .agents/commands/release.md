---
name: release
description: Cut a dispatch release (tag, artifacts, GitHub release).
---
1. Bump `dispatch/__init__.py:__version__` and `pyproject.toml:version`; run `python -m pytest`.
2. `python -m build --wheel --sdist`
3. `git tag -a vX.Y.Z -m "dispatch vX.Y.Z" && git push origin vX.Y.Z`
4. `gh release create vX.Y.Z dist/*.whl dist/*.tar.gz --title "dispatch vX.Y.Z" --notes "<summary>"`
5. Confirm CI is green for the tag and that both install paths from the README work.
