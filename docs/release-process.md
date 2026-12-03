# Release and compatibility policy

## Current status

TwinCheck remains pre-1.0 software. The previously published package is `0.12.0a1`. This branch prepares the non-prerelease package version `0.13.0` in `pyproject.toml`; it is not yet published. Publication occurs only after the reviewed `work` changes are merged to `main` and tag `v0.13.0` is pushed. Merging alone does not publish to PyPI. Pin versions in automation and review the changelog before upgrading.

## Supported compatibility surfaces

| Surface | Current policy |
| --- | --- |
| CLI commands and flags | Documented user interface, but pre-1.0 and allowed to change between alpha releases. Breaking changes must be called out in the changelog and help text. |
| JSON schemas in `docs/*-vN.schema.json` | Versioned artifact formats. Additive optional fields are allowed only when old artifacts remain valid. Breaking format or interpretation changes require a new schema major version/file and migration notes. |
| Stateful sequence and regression-pack files | Their schema filenames define the file-format major version. Unsupported major versions must be rejected rather than silently reinterpreted. |
| Python import API | API v1 is supported through names in `twincheck.api.__all__` and matching package-root exports. Additive API revision 1.1 adds HTTP comparison, sequence comparison, exploration, inference, pack replay and HTML report functions. Breaking public names, signatures or documented return behavior require an API version increment and migration notes. Internal modules are not covered. |
| Report semantics | Reports are evidence artifacts, not proofs of equivalence or complete records of hidden service state. Version the report schema before changing its meaning incompatibly. |

Because the package is below 1.0, users should pin a package version for reproducible automation and review the changelog before upgrading. The documented Python API v1 has its own compatibility marker; report schemas are versioned independently.

## Validate a release candidate locally

Run from the repository root:

```bash
python -m pip install --upgrade build twine
python -m build --outdir dist
python scripts/verify_distribution.py --dist-dir dist
```

The verifier checks that exactly one wheel and one source archive exist, runs `twine check --strict`, verifies required source-distribution contents, installs the wheel into a temporary virtual environment outside the checkout, and exercises the installed CLI and public API. The build has no runtime dependency installation requirement.

## GitHub Actions workflows

- **CI** runs the test suite, Ruff static checks, strict mypy checks on the new typed modules, synthetic regression protocols, strict MkDocs builds and isolated distribution verification on Linux/Python 3.11–3.13 and Windows/Python 3.11.
- **Publish to PyPI** runs only when a `v*` tag is pushed. It checks that the tag matches the version in `pyproject.toml`, runs the full Linux/Python 3.11–3.13 and Windows/Python 3.11 verification matrix, builds and verifies the distributions, publishes to PyPI with OIDC Trusted Publishing, and creates the GitHub Release with generated notes and attached wheel/source artifacts. The jobs are sequential: verification → PyPI → GitHub Release.
- Ordinary pushes and pull-request merges do not publish to PyPI. A release tag must be pushed to the reviewed commit on `main` after the pull request has merged.

## PyPI and GitHub publishing configuration

The following configuration was used for the initial publication and must remain aligned with the workflow identity:

1. Immediately before publishing, confirm that the normalized PyPI project name `twincheck` is still available. A pending publisher does not reserve the project name; the first successful upload creates the project.
2. Retain the existing PyPI Trusted Publisher configuration: owner `ArnabIITP`, repository `TwinCheck`, workflow filename `publish.yml`, and GitHub environment `pypi`. PyPI's workflow field expects the filename, not the full `.github/workflows/` path. The consolidated workflow deliberately keeps the same filename, so no PyPI-side identity change is required.
3. Confirm the GitHub environment is named `pypi`, its deployment branch/tag rule permits the release tag, and any configured reviewer can approve the deployment. No environment secrets or variables are required.
4. Confirm the publishing job has only `contents: read` and `id-token: write` permissions. It must use OIDC, not a long-lived PyPI API token.
5. Confirm the package name, version, owner metadata, MIT license, README rendering, source archive contents and release notes before tagging.
6. Review the generated release notes and attached artifacts from the tag-triggered workflow. The GitHub Release is created only after PyPI publication succeeds; the repository is already public, but that does not itself publish a package.

Trusted Publishing must be configured before the first release workflow is expected to publish successfully. Do not add a PyPI API token to repository secrets as a workaround.

## Release checklist

For each subsequent alpha release:

1. Choose the next version and update both `pyproject.toml` and `src/twincheck/__init__.py` to the same value.
2. Update `CHANGELOG.md` with user-visible changes, migration notes and known limitations.
3. Run the full CI matrix and all pinned synthetic regression protocols.
4. Run the local build and distribution verifier, then inspect the wheel and source archive.
5. Install the wheel in a clean environment and follow the public [quick-start guide](quickstart.md).
6. Review the README, license, third-party notices, security boundaries, report schemas and compatibility policy.
7. Confirm no reports, credentials, customer data or private evidence are included in the artifacts.
8. After the PR is merged into `main`, confirm the existing PyPI Trusted Publisher configuration is intact, then create and push an annotated tag named `vVERSION` pointing to the reviewed commit.
9. The tag workflow verifies the full test matrix, publishes to PyPI, and only then creates the GitHub Release with the verified wheel and source artifacts. Monitor each job and verify the PyPI upload.
10. Verify the PyPI project page and install the exact version from PyPI in a clean environment. Check the installed CLI version and package metadata.

Do not publish a version merely because a workflow passed. The release owner must review the exact source commit and artifacts.

## Security and evidence

TwinCheck is not a sandbox. It executes target commands with the current user's permissions. Real workflow definitions and reports may contain failing inputs and service observations. Do not publish production traces or request bodies without reviewing and sanitizing them.
