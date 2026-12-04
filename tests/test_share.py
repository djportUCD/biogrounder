"""Giving back: what was improved on this machine is found, drafted as one proposal, and hinted at."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yaml

from biogrounder import checks
from biogrounder.config import REPO_KNOWLEDGE, Settings
from biogrounder.knowledge import KnowledgeStore
from biogrounder.mcp_server import build_server


def test_nothing_to_share_in_a_fresh_copy(knowledge_dir):
    out = checks.share_improvements(knowledge_dir)
    assert out["note"].startswith("Nothing to share") and not any(out["counts"].values())
    assert checks.share_hint(knowledge_dir) is None


def test_local_improvements_become_one_proposal(knowledge_dir):
    store = KnowledgeStore(knowledge_dir)
    store.upsert_entry("ob/ob", "MP:0001261", "confirmed", kind="phenotype", source="curator", note="lab shorthand")
    store.upsert_entry("once", "HP:0001513", "learned", kind="phenotype", source="usage")  # seen once: not shared
    store.add_guideline("Prefer MP over HP for phenotypes of mouse models.", ["phenotype"])

    assert "2 improvements" in checks.share_hint(knowledge_dir)
    out = checks.share_improvements(knowledge_dir, by="pytest", version="9.9")
    assert out["counts"] == {"dictionary": 1, "examples": 0, "guidelines": 1}
    saved = yaml.safe_load(Path(out["saved"]).read_text(encoding="utf-8"))
    change = yaml.safe_load(saved["change"])
    assert [e["phrase"] for e in change["dictionary"]["entries"]] == ["ob/ob"]
    assert change["guidelines"]["guidelines"][0]["text"].startswith("Prefer MP")
    assert saved["kind"] == "other" and "9.9" in saved["problem"]
    query = parse_qs(urlsplit(out["submit_url"]).query)
    assert query["template"] == ["proposal.yml"] and "ob/ob" in query["change"][0]
    assert str(knowledge_dir) not in out["submit_url"]  # no local paths in what gets published
    assert "texts analysed on this machine" in out["review_first"]


def test_a_learned_entry_seen_twice_is_shared(knowledge_dir):
    store = KnowledgeStore(knowledge_dir)
    for _ in range(2):
        store.upsert_entry("IVM", "OBI:0000001", "learned", kind="assay", source="usage")
    out = checks.share_improvements(knowledge_dir)
    assert out["counts"]["dictionary"] == 1
    assert (
        yaml.safe_load(yaml.safe_load(Path(out["saved"]).read_text(encoding="utf-8"))["change"])["entries"][0]["count"]
        == 2
    )


def test_the_repository_folder_itself_points_to_a_pull_request():
    out = checks.share_improvements(REPO_KNOWLEDGE)
    assert "pull request" in out["note"] and "saved" not in out


def test_tools_that_teach_it_hint_at_sharing(knowledge_dir, fake_services):
    KnowledgeStore(knowledge_dir).upsert_entry("Duchenne", "MONDO:0010679", "learned", kind="disease", source="usage")
    server = build_server(Settings())
    tm = server._tool_manager

    out = tm.get_tool("refine_review_entry").fn(
        phrase="Duchenne", curie="MONDO:0010679", verdict="confirmed", note="pytest"
    )
    assert "error" not in out and "share_improvements" in out["share_hint"]
