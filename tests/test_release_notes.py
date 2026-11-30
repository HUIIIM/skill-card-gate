"""`.github/release_notes.py` and its place in the release workflow (ruling ①, A and B)."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/release_notes.py"
WORKFLOW = ROOT / ".github/workflows/release.yml"


def notes(tmp_path, changelog, tag="v1.0.0"):
    (tmp_path / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(SCRIPT), tag], cwd=tmp_path, capture_output=True, text=True
    )


def test_the_last_section_stops_at_the_link_reference_footer(tmp_path):
    # A: with the tag's section last, the footer of link references used to
    # be printed as part of the release notes.
    changelog = (
        "# Changelog\n\n## [1.0.0] - 2026-12-05\n\n### Added\n- The gate.\n\n"
        "[1.0.0]: https://example.invalid/compare/v0.9.0...v1.0.0\n"
        "[Unreleased]: https://example.invalid/compare/v1.0.0...HEAD\n"
    )
    result = notes(tmp_path, changelog)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "### Added\n- The gate.\n"


def test_release_notes_are_built_after_the_tests_and_before_anything_is_published():
    # B: the notes step used to run after the archive, SBOM and attestation,
    # so a tag without a CHANGELOG section was attested before it failed.
    steps = WORKFLOW.read_text(encoding="utf-8")
    at = steps.index("- name: Release notes from CHANGELOG.md")
    assert steps.index("- name: Test before releasing") < at
    for later in ("- name: Source archive", "- name: SBOM (SPDX)", "- name: Build provenance"):
        assert at < steps.index(later)
