# Publishing rules

- CI must be green on both matrix entries before a tag.
- Build artifacts only: `dist/` is git-ignored; release assets carry the wheel and sdist.
- `vX.Y.Z` tags are annotated and immutable; never re-tag a published version.
- Install paths in the README must be verified from the release (and from `git+…@vX.Y.Z`) before announcing.
