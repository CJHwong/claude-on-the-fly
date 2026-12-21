"""Claim store edges: validation, hostile files, locking, the CLI, and check()."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import pytest

from claude_on_the_fly import claims
from claude_on_the_fly.claims import Claim, ClaimError, ClaimNotFound, ClaimStore


def make_claim(claim_id: str = "c1", **overrides) -> Claim:
    fields: dict[str, Any] = {
        "id": claim_id,
        "type": "preference",
        "text": "The user prefers short replies.",
        "quote": "keep it short",
        "source_session": "session-1",
        "created": "2026-12-17T02:00:00+00:00",
    }
    fields.update(overrides)
    return Claim(**fields)


@pytest.fixture
def store(tmp_path: Path) -> ClaimStore:
    return ClaimStore(tmp_path / "claims")


def write_raw(store: ClaimStore, name: str, raw: str) -> Path:
    path = store._root / f"{name}.md"
    path.write_text(raw, encoding="utf-8")
    return path


# --- Claim validation ------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"type": "  "}, "claim type must be a non-empty string"),
        ({"text": ""}, "claim text must be a non-empty string"),
        ({"quote": 5}, "claim quote must be a string"),
        ({"approver": None}, "claim approver must be a string"),
        ({"status": "deleted"}, "unknown claim status"),
        ({"supersedes": "other"}, "supersedes must be a tuple of claim ids"),
        ({"supersedes": (1,)}, "supersedes must be a tuple of claim ids"),
        ({"supersedes": ("a", "a")}, "supersedes contains a duplicate id"),
        ({"supersedes": ("c1",)}, "cannot supersede itself"),
    ],
)
def test_claim_rejects_invalid_fields(overrides, message) -> None:
    with pytest.raises(ClaimError, match=message):
        make_claim(**overrides)


# --- parsing hostile or hand-edited files ----------------------------------


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("---\nid: a\ntype: t\nstatus: active\nbody\n", "unterminated YAML"),
        ("---\n- one\n- two\n---\ntext\n", "frontmatter is not a mapping"),
        ("---\nid: a\ntype: t\n---\ntext\n", "missing 'status'"),
        (
            "---\nid: a\ntype: t\nstatus: active\nsupersedes: b\n---\ntext\n",
            "supersedes must be a list",
        ),
        (
            "---\nid: a\ntype: ''\nstatus: active\n---\ntext\n",
            "a.md: claim type must be a non-empty string",
        ),
    ],
)
def test_get_refuses_malformed_claim_files(store, raw, message) -> None:
    write_raw(store, "a", raw)
    with pytest.raises(ClaimError, match=message):
        store.get("a")


def test_unquoted_yaml_timestamps_are_normalised_to_iso_strings(store) -> None:
    write_raw(
        store,
        "a",
        "---\nid: a\ntype: t\nstatus: active\n"
        "created: 2026-12-17T02:00:00+00:00\n"
        "approved_at: 2026-12-18\n---\ntext\n",
    )
    claim = store.get("a")
    assert claim.created == "2026-12-17T02:00:00+00:00"
    assert claim.approved_at == "2026-12-18"


def test_index_title_is_truncated_with_an_ellipsis(store) -> None:
    store.add(make_claim(text="word " * 60))
    line = store.render_index().splitlines()[-1]
    title = line.split("] ", 1)[1]
    assert title.endswith("…")
    assert len(title) == claims._TITLE_LENGTH


def test_get_refuses_a_filename_id_mismatch(store) -> None:
    write_raw(store, "a", "---\nid: b\ntype: t\nstatus: active\n---\ntext\n")
    with pytest.raises(ClaimError, match="does not match filename id 'a'"):
        store.get("a")


# --- store root and file safety ---------------------------------------------


def test_root_that_is_not_a_directory_is_refused(tmp_path, monkeypatch) -> None:
    root = tmp_path / "claims"
    root.write_text("not a directory", encoding="utf-8")
    # mkdir(exist_ok=True) would raise FileExistsError first; the guard is for
    # the state after mkdir returns, so make mkdir report success.
    monkeypatch.setattr(Path, "mkdir", lambda self, *a, **k: None)
    with pytest.raises(ClaimError, match="not a directory"):
        ClaimStore(root)


def test_root_swapped_for_a_symlink_after_construction_is_refused(
    store, tmp_path
) -> None:
    store.add(make_claim())
    real = tmp_path / "elsewhere"
    store._root.rename(real)
    store._root.symlink_to(real, target_is_directory=True)
    with pytest.raises(ClaimError, match="claim store root is a symlink"):
        store.add(make_claim("c2"))
    with pytest.raises(ClaimError, match="claim store root is a symlink"):
        store._write(make_claim("c3"))
    assert not (real / "c2.md").exists()
    assert not (real / "c3.md").exists()


@pytest.fixture
def permissive_umask():
    """The tightening cases are about a loose directory. A fresh one is
    loose only under a permissive umask: under 077, which
    scripts/verify-macos.sh sets, the store's mkdir is already 700 and
    there is nothing to tighten or log."""
    previous = os.umask(0o022)
    yield
    os.umask(previous)


@pytest.mark.parametrize("existing", [True, False])
def test_permission_tightening_failure_is_logged_not_raised(
    tmp_path, monkeypatch, caplog, existing, permissive_umask
) -> None:
    root = tmp_path / "claims"
    if existing:
        root.mkdir(mode=0o755)
        root.chmod(0o755)

    def refuse(self, mode):
        raise OSError("chmod refused")

    monkeypatch.setattr(Path, "chmod", refuse)
    with caplog.at_level(logging.WARNING, logger=claims.logger.name):
        ClaimStore(root)
    assert "could not check/tighten permissions" in caplog.text
    assert "chmod refused" in caplog.text


def test_symlinked_claim_file_is_refused_by_digest_and_get(store, tmp_path) -> None:
    target = tmp_path / "target.md"
    target.write_text("---\nid: c1\ntype: t\nstatus: active\n---\nx\n", "utf-8")
    (store._root / "c1.md").symlink_to(target)
    with pytest.raises(ClaimError, match="claim file is a symlink"):
        store.digest("c1")
    with pytest.raises(ClaimError, match="claim file is a symlink"):
        store.get("c1")


def test_digest_of_a_missing_claim_is_not_found(store) -> None:
    with pytest.raises(ClaimNotFound):
        store.digest("nope")


def test_failed_atomic_replace_leaves_no_temp_file_and_reraises(
    store, monkeypatch
) -> None:
    def broken(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(OSError, match="disk full"):
        store.add(make_claim())
    monkeypatch.undo()
    assert list(store._root.glob(".*.tmp")) == []
    assert not (store._root / "c1.md").exists()


# --- write-path refusals ------------------------------------------------------


def test_superseded_claim_cannot_be_proposed(store) -> None:
    with pytest.raises(ClaimError, match="superseded claim cannot be proposed"):
        store.propose(make_claim(status="superseded"))


def test_propose_over_an_unreadable_existing_file_refuses_the_id(store) -> None:
    # _scan skips the corrupt file, so only the write-time check sees the id.
    write_raw(store, "c9", "not a claim at all")
    with pytest.raises(ClaimError, match="claim id already exists: 'c9'"):
        store.propose(make_claim("c9", status="proposed"))
    assert (store._root / "c9.md").read_text(encoding="utf-8") == "not a claim at all"


def test_approve_requires_a_digest_and_refuses_a_stale_one(store) -> None:
    store.propose(make_claim(status="proposed"))
    with pytest.raises(ClaimError, match="requires the digest"):
        store.approve("c1", "op", "  ")
    with pytest.raises(ClaimError, match="digest mismatch"):
        store.approve("c1", "op", "0" * 64)
    assert store.get("c1").status == "proposed"


def test_approve_refuses_a_claim_that_is_already_active(store) -> None:
    store.add(make_claim())
    with pytest.raises(ClaimError, match="is active, not proposed"):
        store.approve("c1", "op", store.digest("c1"))


def test_supersede_refuses_self_replacement(store) -> None:
    store.add(make_claim())
    with pytest.raises(ClaimError, match="cannot supersede itself"):
        store.supersede("c1", make_claim("c1"))


def test_supersede_refuses_a_replacement_with_superseded_status(store) -> None:
    store.add(make_claim())
    with pytest.raises(ClaimError, match="add\\(\\) stores active claims"):
        store.supersede("c1", make_claim("c2", status="superseded"))
    assert store.get("c1").status == "active"


def test_activation_refuses_to_supersede_a_non_active_claim(store) -> None:
    store.propose(make_claim("p1", status="proposed"))
    with pytest.raises(ClaimError, match="supersedes 'p1', which is proposed"):
        store.add(make_claim("c2", supersedes=("p1",)))
    assert not (store._root / "c2.md").exists()


# --- check() ------------------------------------------------------------------


def test_check_reports_symlinked_files(store, tmp_path) -> None:
    target = tmp_path / "target.md"
    target.write_text("x", encoding="utf-8")
    (store._root / "link.md").symlink_to(target)
    assert "link.md: claim file is a symlink" in store.check()


def test_check_reports_id_filename_mismatch(store) -> None:
    write_raw(store, "a", "---\nid: b\ntype: t\nstatus: active\n---\ntext\n")
    assert any("does not match filename id 'a'" in item for item in store.check())


def test_check_reports_active_claim_replaced_by_another_active_claim(store) -> None:
    store.add(make_claim("old"))
    write_raw(
        store,
        "new",
        "---\nid: new\ntype: t\nstatus: active\nsupersedes: [old]\n---\ntext\n",
    )
    assert "claim 'old' is active but already superseded by an active claim" in (
        store.check()
    )


def test_check_reports_superseded_claim_without_successor(store) -> None:
    write_raw(store, "old", "---\nid: old\ntype: t\nstatus: superseded\n---\ntext\n")
    assert "claim 'old' is superseded but has no successor" in store.check()


def test_check_reports_proposal_carrying_approval_fields(store) -> None:
    write_raw(
        store,
        "p",
        "---\nid: p\ntype: t\nstatus: proposed\napprover: mallory\n---\ntext\n",
    )
    problems = store.check()
    assert any(
        "claim 'p' is proposed but carries approval fields" in x for x in problems
    )


# --- the cotf-claims CLI ----------------------------------------------------------


def run_cli(capsys, *argv: str) -> tuple[int, str, str]:
    code = claims.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_propose_list_approve_check_round_trip(tmp_path, capsys) -> None:
    root = str(tmp_path / "store")
    code, out, _ = run_cli(
        capsys,
        "--root",
        root,
        "propose",
        "--type",
        "fact",
        "--text",
        "Sky is blue",
        "--id",
        "sky",
    )
    assert (code, out) == (0, "proposed sky\n")

    code, out, _ = run_cli(capsys, "--root", root, "list", "--status", "proposed")
    digest = ClaimStore(Path(root)).digest("sky")
    assert code == 0
    assert f"`sky` [fact] Sky is blue (proposed) digest={digest}" in out

    code, out, _ = run_cli(
        capsys, "--root", root, "approve", "sky", "--approver", "op", "--digest", digest
    )
    assert code == 0
    assert out.startswith("approved sky by op at ")

    code, out, _ = run_cli(capsys, "--root", root, "check")
    assert (code, out) == (0, "ok\n")


def test_cli_list_all_shows_every_status_and_none_marker(tmp_path, capsys) -> None:
    root = tmp_path / "store"
    code, out, _ = run_cli(capsys, "--root", str(root), "list", "--status", "all")
    assert (code, out) == (0, "(none)\n")

    store = ClaimStore(root)
    store.add(make_claim("old"))
    store.supersede("old", make_claim("new"))
    store.propose(make_claim("pending", status="proposed"))
    code, out, _ = run_cli(capsys, "--root", str(root), "list", "--status", "all")
    assert code == 0
    assert "`new` [preference]" in out and "(active)" in out
    assert "`pending`" in out and "(proposed) digest=" in out
    assert "`old`" in out and "(superseded)" in out


def test_cli_propose_with_supersedes_list(tmp_path, capsys) -> None:
    root = tmp_path / "store"
    ClaimStore(root).add(make_claim("old"))
    code, _, _ = run_cli(
        capsys,
        "--root",
        str(root),
        "propose",
        "--type",
        "fact",
        "--text",
        "new",
        "--id",
        "new",
        "--supersedes",
        "old, ,",
    )
    assert code == 0
    assert ClaimStore(root).get("new").supersedes == ("old",)


def test_cli_check_exits_one_and_prints_problems(tmp_path, capsys) -> None:
    root = tmp_path / "store"
    store = ClaimStore(root)
    write_raw(store, "old", "---\nid: old\ntype: t\nstatus: superseded\n---\ntext\n")
    code, out, _ = run_cli(capsys, "--root", str(root), "check")
    assert code == 1
    assert "claim 'old' is superseded but has no successor" in out


def test_cli_store_error_exits_two_on_stderr(tmp_path, capsys) -> None:
    code, out, err = run_cli(
        capsys,
        "--root",
        str(tmp_path / "s"),
        "approve",
        "ghost",
        "--approver",
        "op",
        "--digest",
        "0" * 64,
    )
    assert code == 2
    assert out == ""
    # ClaimNotFound is also a KeyError, so str() quotes the message.
    assert err.startswith("cotf-claims: ")
    assert "no such claim: 'ghost'" in err


# --- default root resolution ------------------------------------------------------


def test_default_root_prefers_the_claims_root_override(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("COTF_CLAIMS_ROOT", str(tmp_path / "custom"))
    monkeypatch.setenv("COTF_DATA_DIR", str(tmp_path / "data"))
    assert claims._default_root() == tmp_path / "custom"


def test_default_root_uses_the_data_dir_override(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("COTF_CLAIMS_ROOT", raising=False)
    monkeypatch.setenv("COTF_DATA_DIR", str(tmp_path / "data"))
    assert claims._default_root() == tmp_path / "data" / "state" / "claims"


def test_default_root_falls_back_to_the_home_directory(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("COTF_CLAIMS_ROOT", raising=False)
    monkeypatch.delenv("COTF_DATA_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    assert claims._default_root() == (
        tmp_path / "home" / ".claude-on-the-fly" / "state" / "claims"
    )
