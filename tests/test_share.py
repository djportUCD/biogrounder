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
    assert out["note"].startswith("Nothing new to share") and not any(out["counts"].values())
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
    assert "phrases and notes" in out["review_first"]


def test_a_learned_entry_seen_twice_is_shared(knowledge_dir):
    store = KnowledgeStore(knowledge_dir)
    for _ in range(2):
        store.upsert_entry("in vitro mix", "OBI:0000001", "learned", kind="assay", source="usage")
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


def test_what_was_drafted_is_not_offered_again(knowledge_dir):
    KnowledgeStore(knowledge_dir).upsert_entry("ob/ob", "MP:0001261", "confirmed", kind="phenotype")
    first = checks.share_improvements(knowledge_dir)
    assert first["counts"]["dictionary"] == 1
    assert checks.share_hint(knowledge_dir) is None  # drafted: no more nudging
    second = checks.share_improvements(knowledge_dir)
    assert "saved" not in second and "again=True" in second["note"]
    again = checks.share_improvements(knowledge_dir, again=True)
    assert again["counts"]["dictionary"] == 1 and again["saved"] != first["saved"]


def test_files_as_first_installed_are_not_mistaken_for_improvements(knowledge_dir):
    """A newer release changed a shipped guideline; the person's untouched old copy is not their improvement."""
    import shutil

    from biogrounder.config import SHIPPED

    shutil.copytree(knowledge_dir, knowledge_dir / SHIPPED, ignore=shutil.ignore_patterns(SHIPPED, "proposals", "runs"))
    store = KnowledgeStore(knowledge_dir)
    g = store.list_guidelines()[0]
    store.remove_guideline(g.id)
    store.add_guideline(g.text + " (old wording)", g.kinds)  # pretend: the shipped text at install time
    (knowledge_dir / SHIPPED / "guidelines.yaml").write_text(
        (knowledge_dir / "guidelines.yaml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    assert checks.share_improvements(knowledge_dir)["counts"]["guidelines"] == 0


def test_an_unreadable_file_never_breaks_a_teaching_tool(knowledge_dir, fake_services):
    (knowledge_dir / "examples" / "broken.yaml").write_text("id: broken\n", encoding="utf-8")  # no text: invalid
    assert checks.share_hint(knowledge_dir) is None
    assert "could not read" in checks.share_improvements(knowledge_dir)["error"]
    server = build_server(Settings())
    out = server._tool_manager.get_tool("refine_add_guideline").fn(text="Prefer MP for mouse phenotypes.")
    assert "error" not in out and out["text"] == "Prefer MP for mouse phenotypes."
