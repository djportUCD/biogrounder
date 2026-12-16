"""A knowledge folder named by BIOGROUNDER_KNOWLEDGE_DIR that is new or empty gets the release's files."""

from __future__ import annotations

import shutil

from biogrounder import seeding
from biogrounder.config import SHIPPED, resolve_knowledge_dir
from biogrounder.knowledge import KnowledgeStore


def test_a_new_folder_gets_the_release_files_and_its_sources(tmp_path, monkeypatch):
    folder = tmp_path / "new" / "knowledge"
    monkeypatch.setenv("BIOGROUNDER_KNOWLEDGE_DIR", str(folder))
    assert resolve_knowledge_dir() == folder.resolve()
    for name in ("config.yaml", "sources.yaml", "guidelines.yaml", "dictionary.yaml", "examples"):
        assert (folder / name).exists() and (folder / SHIPPED / name).exists(), name
    ids = {s["id"] for s in KnowledgeStore(folder).list_sources_raw()}
    assert {"ols", "mygene", "ncbi_orthologs"} <= ids


def test_an_empty_folder_with_runs_keeps_them_and_its_own_files(tmp_path, monkeypatch):
    folder = tmp_path / "k"
    (folder / "runs").mkdir(parents=True)
    (folder / "runs" / "r1.json").write_text("{}", encoding="utf-8")
    (folder / "guidelines.yaml").write_text("guidelines: []\n", encoding="utf-8")
    monkeypatch.setenv("BIOGROUNDER_KNOWLEDGE_DIR", str(folder))
    resolve_knowledge_dir()
    assert (folder / "runs" / "r1.json").read_text(encoding="utf-8") == "{}"
    assert (folder / "guidelines.yaml").read_text(encoding="utf-8") == "guidelines: []\n"
    assert (folder / "sources.yaml").exists() and (folder / "config.yaml").exists()


def test_a_folder_with_its_own_settings_is_left_as_it_is(tmp_path, monkeypatch):
    folder = tmp_path / "mine"
    folder.mkdir()
    (folder / "config.yaml").write_text("review_threshold: 0.5\n", encoding="utf-8")
    monkeypatch.setenv("BIOGROUNDER_KNOWLEDGE_DIR", str(folder))
    resolve_knowledge_dir()
    assert sorted(p.name for p in folder.iterdir()) == ["config.yaml"]


def test_a_seed_that_stopped_is_finished_at_the_next_start(tmp_path, monkeypatch):
    folder = tmp_path / "k"
    monkeypatch.setenv("BIOGROUNDER_KNOWLEDGE_DIR", str(folder))
    real = shutil.copy2

    def flaky(src, dst, *a, **k):
        if str(dst).endswith("sources.yaml"):
            raise OSError("interrupted")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(shutil, "copy2", flaky)
    resolve_knowledge_dir()  # it still starts
    assert not (folder / "sources.yaml").exists() and not (folder / "config.yaml").exists()
    monkeypatch.setattr(shutil, "copy2", real)
    resolve_knowledge_dir()
    assert (folder / "sources.yaml").exists() and (folder / "config.yaml").exists()
    assert not list(folder.rglob(".tmp-*"))


def test_a_folder_with_its_own_guidelines_still_gets_the_release_guidelines(tmp_path, monkeypatch):
    folder = tmp_path / "k"
    folder.mkdir()
    (folder / "guidelines.yaml").write_text("guidelines: []\n", encoding="utf-8")
    monkeypatch.setenv("BIOGROUNDER_KNOWLEDGE_DIR", str(folder))
    resolve_knowledge_dir()
    assert not (folder / SHIPPED / "guidelines.yaml").exists()  # it did not start from the release's
    assert seeding.bring_up_to_date(folder)["guidelines_added"]


def test_a_second_process_starting_mid_seed_has_sources(tmp_path, monkeypatch):
    folder = tmp_path / "k"
    monkeypatch.setenv("BIOGROUNDER_KNOWLEDGE_DIR", str(folder))
    real = shutil.copy2
    seen: dict = {}

    def copy_then_peek(src, dst, *a, **k):
        r = real(src, dst, *a, **k)
        if str(dst).endswith("config.yaml") and SHIPPED not in str(dst) and not seen:
            seen["ids"] = []  # the other process, once: it may seed too
            seen["ids"] = [s["id"] for s in KnowledgeStore(resolve_knowledge_dir()).list_sources_raw()]
        return r

    monkeypatch.setattr(shutil, "copy2", copy_then_peek)
    resolve_knowledge_dir()
    assert seen["ids"]
