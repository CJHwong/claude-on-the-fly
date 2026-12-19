"""Claim-style memory: provenance, approval gate, and supersedes chains."""

from __future__ import annotations

import os
import shutil
import stat

import pytest
import yaml

from claude_on_the_fly.claims import Claim, ClaimError, ClaimNotFound, ClaimStore


def make_claim(claim_id: str = "c1", **overrides) -> Claim:
    fields = {
        "id": claim_id,
        "type": "preference",
        "text": "The user prefers Traditional Chinese replies.",
        "quote": "請用繁體中文回覆",
        "source_session": "session-42",
        "created": "2026-12-17T02:00:00+00:00",
    }
    fields.update(overrides)
    return Claim(**fields)


@pytest.fixture
def store(tmp_path) -> ClaimStore:
    return ClaimStore(tmp_path / "claims")


class TestFormat:
    def test_round_trip_preserves_every_field(self, store, tmp_path):
        claim = make_claim(
            text="First line.\n---\nSecond line after a rule.\n",
            supersedes=(),
        )
        store.add(claim)

        assert store.get("c1") == claim

        raw = (tmp_path / "claims" / "c1.md").read_text(encoding="utf-8")
        assert raw.startswith("---\n")
        frontmatter = yaml.safe_load(raw.split("---\n")[1])
        assert frontmatter["id"] == "c1"
        assert frontmatter["status"] == "active"
        assert frontmatter["quote"] == "請用繁體中文回覆"
        assert "First line." in raw

    def test_missing_id_and_created_are_filled_in(self, store):
        stored = store.add(make_claim(id="", created=""))
        assert stored.id.startswith("claim-")
        assert stored.created
        assert store.get(stored.id) == stored

    def test_file_is_0600(self, store, tmp_path):
        store.add(make_claim())
        mode = stat.S_IMODE((tmp_path / "claims" / "c1.md").stat().st_mode)
        assert mode == 0o600

    def test_duplicate_id_is_rejected(self, store):
        store.add(make_claim())
        with pytest.raises(ClaimError, match="already exists"):
            store.add(make_claim(text="A different claim, same id."))

    def test_path_unsafe_id_is_rejected(self, store):
        with pytest.raises(ClaimError, match="invalid claim id"):
            store.add(make_claim(id="../escape"))
        with pytest.raises(ClaimError, match="invalid claim id"):
            store.get("../escape")

    def test_get_missing_claim(self, store):
        with pytest.raises(ClaimNotFound):
            store.get("nope")

    def test_reads_are_on_demand_not_cached(self, store, tmp_path):
        store.add(make_claim())
        # A claim file appearing after the store was created is visible on
        # the next read; nothing was loaded into memory up front.
        other = ClaimStore(tmp_path / "elsewhere")
        other.add(make_claim("c2", text="Written by another store instance."))
        shutil.copy(tmp_path / "elsewhere" / "c2.md", tmp_path / "claims" / "c2.md")
        assert [c.id for c in store.list_active()] == ["c1", "c2"]


class TestApprovalGate:
    def test_proposed_claim_is_not_active(self, store):
        stored = store.propose(make_claim())
        assert stored.status == "proposed"
        assert store.list_active() == []
        assert "c1" not in store.render_index()
        assert [c.id for c in store.list_proposed()] == ["c1"]

    def test_approve_makes_it_active(self, store):
        store.propose(make_claim())
        approved = store.approve("c1", approver="user", digest=store.digest("c1"))
        assert approved.status == "active"
        assert [c.id for c in store.list_active()] == ["c1"]
        assert store.list_proposed() == []

    def test_approve_requires_an_approver(self, store):
        store.propose(make_claim())
        with pytest.raises(ClaimError, match="approver"):
            store.approve("c1", approver="  ", digest=store.digest("c1"))
        assert store.list_active() == []

    def test_approve_rejects_non_proposed(self, store):
        store.add(make_claim())
        with pytest.raises(ClaimError, match="not proposed"):
            store.approve("c1", approver="user", digest=store.digest("c1"))

    def test_add_rejects_proposed_status(self, store):
        with pytest.raises(ClaimError, match="propose"):
            store.add(make_claim(status="proposed"))


class TestSupersedes:
    def test_chain_keeps_old_claims_on_disk(self, store, tmp_path):
        store.add(make_claim("c1", text="Version one."))
        store.supersede("c1", make_claim("c2", text="Version two."))
        store.supersede("c2", make_claim("c3", text="Version three."))

        assert [c.id for c in store.list_active()] == ["c3"]
        assert store.get("c1").status == "superseded"
        assert store.get("c2").status == "superseded"
        assert store.get("c2").supersedes == ("c1",)
        assert store.get("c3").supersedes == ("c2",)
        # Errors are superseded, never deleted: the whole chain remains.
        for claim_id in ("c1", "c2", "c3"):
            assert (tmp_path / "claims" / f"{claim_id}.md").is_file()
        assert store.check() == []

    def test_proposed_replacement_does_not_supersede_until_approved(self, store):
        store.add(make_claim("c1", text="Version one."))
        store.supersede("c1", make_claim("c2", text="Version two.", status="proposed"))

        assert [c.id for c in store.list_active()] == ["c1"]
        assert store.get("c1").status == "active"

        store.approve("c2", approver="user", digest=store.digest("c2"))
        assert [c.id for c in store.list_active()] == ["c2"]
        assert store.get("c1").status == "superseded"
        assert store.check() == []

    def test_supersede_missing_or_inactive_claim_fails(self, store):
        with pytest.raises(ClaimNotFound):
            store.supersede("ghost", make_claim("c2"))
        store.add(make_claim("c1"))
        store.supersede("c1", make_claim("c2"))
        with pytest.raises(ClaimError, match="only an active claim"):
            store.supersede("c1", make_claim("c3"))


class TestCheck:
    def test_healthy_store_reports_nothing(self, store):
        store.add(make_claim())
        store.propose(make_claim("c2", text="Pending."))
        assert store.check() == []

    def test_broken_chain_is_reported(self, store, tmp_path):
        store.add(make_claim("c1"))
        store.supersede("c1", make_claim("c2"))
        os.unlink(tmp_path / "claims" / "c1.md")

        problems = store.check()
        assert any("broken chain" in p and "'c1'" in p for p in problems)

    def test_duplicate_id_is_reported(self, store, tmp_path):
        store.add(make_claim("c1"))
        shutil.copy(tmp_path / "claims" / "c1.md", tmp_path / "claims" / "copy.md")
        problems = store.check()
        assert any("duplicate claim id" in p for p in problems)

    def test_cycle_is_reported(self, store, tmp_path):
        root = tmp_path / "claims"
        for claim_id, target in (("a", "b"), ("b", "a")):
            (root / f"{claim_id}.md").write_text(
                "---\n"
                f"id: {claim_id}\n"
                "type: fact\n"
                f"supersedes: [{target}]\n"
                "status: superseded\n"
                "---\n"
                f"Claim {claim_id}.\n",
                encoding="utf-8",
            )
        problems = store.check()
        assert any("cycle" in p for p in problems)

    def test_unparseable_file_is_reported_not_raised(self, store, tmp_path):
        (tmp_path / "claims" / "junk.md").write_text(
            "no frontmatter here\n", encoding="utf-8"
        )
        problems = store.check()
        assert any("junk.md" in p for p in problems)


class TestRenderIndex:
    def test_index_has_titles_only(self, store):
        store.add(
            make_claim(
                text="Prefers Traditional Chinese.\n"
                "A long second line that must not be injected.",
                quote="a verbatim quote that must not be injected",
            )
        )
        store.propose(make_claim("c2", text="Unapproved title."))
        store.add(make_claim("c3", text="Old belief."))
        store.supersede("c3", make_claim("c4", text="New belief."))

        index = store.render_index()
        assert "Prefers Traditional Chinese." in index
        assert "New belief." in index
        assert "second line" not in index
        assert "verbatim quote" not in index
        assert "Unapproved title." not in index
        assert "Old belief." not in index

    def test_empty_index(self, store):
        assert "(none)" in store.render_index()
