# Release process

1. Update `CHANGELOG.md` with the new version section.
2. Tag the release: `git tag vX.Y.Z`.
3. Build artifacts (Linux x86-64) and attach them to the GitHub release.
4. Publish release notes from `CHANGELOG.md`.

Protea currently targets Linux x86-64 only. See `docs/compatibility.md`.