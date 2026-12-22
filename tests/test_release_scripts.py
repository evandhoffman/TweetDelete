"""Tests for release and commit-hygiene scripts in scripts/."""

from __future__ import annotations

import logging
from pathlib import Path

import check_public
import check_version
import pytest
import refuse_session_ids
import release_notes

CHANGELOG = """# Changelog

## 1.1.0 (2026-01-02)

- Added `--execute` flag.

## 1.0.0 (2026-01-01)

- First release.

## 0.9.0

"""

# Construct synthetic matches by concatenation so this file never carries a
# literal session URL, session ID, or trailer.
URL_HIT = "https://claude.ai/code/" + "session_" + "A" * 12
URL_HIT_MIXED = "https://Claude.AI/code/" + "Session_" + "A" * 12
BARE_ID_HIT = "session_" + "01" + "a1B2" * 6
TRAILER_SESSION = "Claude-" + "Session: abc123"
TRAILER_SESSION_LOWER = "claude-" + "session: abc123"
TRAILER_COAUTHOR = "Co-Authored-" + "By: Claude <noreply@example.com>"
TRAILER_COAUTHOR_LOWER = "  co-authored-" + "by: claude"


@pytest.fixture
def sample_project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "1.2.3"\n', encoding="utf-8"
    )
    package = tmp_path / "src" / "pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text('__version__ = "1.2.3"\n', encoding="utf-8")
    return tmp_path


def test_check_version_accepts_sync_without_tag(sample_project: Path) -> None:
    assert check_version.main(["--root", str(sample_project)]) == 0


def test_check_version_refuses_mismatch_without_tag(
    sample_project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (sample_project / "src" / "pkg" / "__init__.py").write_text(
        '__version__ = "1.2.2"\n', encoding="utf-8"
    )
    with caplog.at_level(logging.ERROR):
        assert check_version.main(["--root", str(sample_project)]) == 1
    assert "version declarations disagree" in caplog.text


def test_check_version_refuses_missing_init_version(
    sample_project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (sample_project / "src" / "pkg" / "__init__.py").write_text(
        '"""empty"""\n', encoding="utf-8"
    )
    with caplog.at_level(logging.ERROR):
        assert check_version.main(["--root", str(sample_project)]) == 1
    assert "no __version__ found" in caplog.text


def test_check_version_refuses_missing_pyproject(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        assert check_version.main(["--root", str(tmp_path)]) == 1
    assert "could not read declared versions" in caplog.text


def test_check_version_refuses_tag_that_disagrees(
    sample_project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        assert check_version.main(["v9.9.9", "--root", str(sample_project)]) == 1
    assert "pyproject.toml says 1.2.3, tag says 9.9.9" in caplog.text
    assert "src/pkg/__init__.py says 1.2.3, tag says 9.9.9" in caplog.text


def test_check_version_refuses_lagging_init_against_tag(
    sample_project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (sample_project / "src" / "pkg" / "__init__.py").write_text(
        '__version__ = "1.2.2"\n', encoding="utf-8"
    )
    with caplog.at_level(logging.ERROR):
        assert check_version.main(["v1.2.3", "--root", str(sample_project)]) == 1
    assert "src/pkg/__init__.py says 1.2.2, tag says 1.2.3" in caplog.text


def test_check_version_accepts_matching_tag(sample_project: Path) -> None:
    assert check_version.main(["v1.2.3", "--root", str(sample_project)]) == 0


def test_check_version_defaults_to_repo_root() -> None:
    assert Path(__file__).resolve().parent.parent == check_version.ROOT
    assert check_version.main([]) == 0


def test_release_notes_returns_section_body() -> None:
    assert release_notes.section(CHANGELOG, "v1.1.0") == "- Added `--execute` flag."
    assert release_notes.section(CHANGELOG, "1.0.0") == "- First release."


def test_release_notes_returns_empty_for_empty_or_missing_section() -> None:
    assert release_notes.section(CHANGELOG, "0.9.0") == ""
    assert release_notes.section(CHANGELOG, "9.9.9") == ""


def test_release_notes_refuses_missing_section(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    changelog = tmp_path / "changelog.md"
    changelog.write_text(CHANGELOG, encoding="utf-8")
    args = ["v9.9.9", "--changelog", str(changelog), "--output", str(tmp_path / "n.md")]
    with caplog.at_level(logging.ERROR):
        assert release_notes.main(args) == 1
    assert "no section for 9.9.9 in" in caplog.text


def test_release_notes_refuses_missing_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    args = ["v1.1.0", "--changelog", str(tmp_path / "missing.md")]
    with caplog.at_level(logging.ERROR):
        assert release_notes.main(args) == 1
    assert "could not read" in caplog.text


def test_release_notes_writes_output_file(tmp_path: Path) -> None:
    changelog = tmp_path / "changelog.md"
    changelog.write_text(CHANGELOG, encoding="utf-8")
    notes = tmp_path / "notes.md"
    args = ["v1.1.0", "--changelog", str(changelog), "--output", str(notes)]
    assert release_notes.main(args) == 0
    assert notes.read_text(encoding="utf-8") == "- Added `--execute` flag.\n"


def test_release_notes_validates_without_output(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    changelog = tmp_path / "changelog.md"
    changelog.write_text(CHANGELOG, encoding="utf-8")
    with caplog.at_level(logging.INFO):
        assert release_notes.main(["v1.0.0", "--changelog", str(changelog)]) == 0
    assert "found 1 lines for 1.0.0" in caplog.text


@pytest.mark.parametrize(
    "sample",
    [
        f"feat: work\n\nSee {URL_HIT}\n",
        f"feat: work\n\nSee {URL_HIT_MIXED}\n",
        f"fix: trace {BARE_ID_HIT} removed",
        f"chore: update\n\n{TRAILER_SESSION}\n",
        f"chore: update\n\n  {TRAILER_SESSION}\n",
        f"chore: update\n\n{TRAILER_SESSION_LOWER}\n",
        f"chore: update\n\n{TRAILER_COAUTHOR}\n",
        f"chore: update\n\n{TRAILER_COAUTHOR_LOWER}\n",
    ],
)
def test_refuse_session_ids_catches_forbidden_forms(sample: str) -> None:
    assert refuse_session_ids.hits(sample)


@pytest.mark.parametrize(
    "sample",
    [
        "cli: add --execute flag\n\nDry run stays the default.\n",
        (
            "docs: document baseline D6\n\n"
            "Do not include a claude.ai/code/session_ URL, a session_01 ID, "
            "a Claude-" + "Session: trailer, or a Co-Authored-" + "By: Claude line.\n"
        ),
        "test: short session_01abc token is not a full session ID\n",
    ],
)
def test_refuse_session_ids_allows_clean_text(sample: str) -> None:
    assert refuse_session_ids.hits(sample) == []


def test_refuse_session_ids_text_mode_accepts_and_refuses(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert refuse_session_ids.main(["--text", "cli: add --version"]) == 0
    with caplog.at_level(logging.ERROR):
        assert (
            refuse_session_ids.main(["--text", f"fix: bad\n\n{TRAILER_SESSION}"]) == 1
        )
    assert "refused:" in caplog.text
    assert "baseline D6" in caplog.text


def test_refuse_session_ids_commit_msg_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clean = tmp_path / "CLEAN_EDITMSG"
    clean.write_text(
        "ci: add session guard\n\n"
        f"# {TRAILER_SESSION}\n"
        "# ------------------------ >8 ------------------------\n"
        "diff --git a/README.md b/README.md\n"
        f" {TRAILER_COAUTHOR}\n",
        encoding="utf-8",
    )
    assert refuse_session_ids.main([str(clean)]) == 0

    dirty = tmp_path / "DIRTY_EDITMSG"
    dirty.write_text(f"ci: bad\n\n{URL_HIT}\n", encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        assert refuse_session_ids.main([str(dirty)]) == 1
    assert "commit message" in caplog.text


def test_refuse_session_ids_git_range(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        refuse_session_ids,
        "_commit_messages",
        lambda _rev_range: [
            ("1111111111", "docs: clean commit\n"),
            ("2222222222", f"feat: dirty\n\n{TRAILER_COAUTHOR}\n"),
        ],
    )
    with caplog.at_level(logging.ERROR):
        assert refuse_session_ids.main(["--git-range", "HEAD~2..HEAD"]) == 1
    assert "commit 2222222222" in caplog.text


def test_refuse_session_ids_rejects_empty_git_range(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc:
        refuse_session_ids.main(["--git-range", ""])
    assert exc.value.code == 2
    assert "--git-range must not be empty" in capsys.readouterr().err


def test_guard_and_tests_are_clean() -> None:
    assert refuse_session_ids.__file__ is not None
    script_text = Path(refuse_session_ids.__file__).read_text(encoding="utf-8")
    test_text = Path(__file__).read_text(encoding="utf-8")
    assert refuse_session_ids.hits(script_text) == []
    assert refuse_session_ids.hits(test_text) == []


@pytest.mark.parametrize(
    ("sample", "expected_rule"),
    [
        ("host = " + "192." + "168.1.5", "lan-ip-192-168"),
        ("host = " + "10." + "0.0.4", "lan-ip-10"),
        ("host = " + "172." + "16.5.2", "lan-ip-172"),
        ("peer = " + "100." + "64.1.2", "cgnat-ip"),
        ("url = https://box" + ".internal/api", "private-dns"),
        ("ssh box" + ".ts.net", "private-dns"),
        ("dir = " + "/Users/" + "alice/repo", "home-path"),
        ("dir = " + "/home/" + "alice/repo", "home-path"),
        ("secret = " + "op://" + "Vault/Item/password", "op-uri"),
        ("runs-on: [" + "self-" + "hosted, Linux]", "private-runner"),
    ],
)
def test_check_public_catches_private_markers(sample: str, expected_rule: str) -> None:
    hits = check_public.scan_text(sample)
    assert any(rule == expected_rule for _line, rule in hits)


def test_check_public_allows_clean_text_and_passes_on_this_repo(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert check_public.main(["--text", "runs-on: ubuntu-latest\n"]) == 0

    dirty = tmp_path / "leak.txt"
    dirty.write_text("ip=" + "192." + "168.10.20\n", encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        assert check_public.main([str(dirty), "--root", str(tmp_path)]) == 1
    assert "lan-ip-192-168" in caplog.text

    # This repository itself must pass cleanly.
    assert check_public.main([]) == 0
