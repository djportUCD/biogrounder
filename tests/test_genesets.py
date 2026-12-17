"""The curated gene sets of the Monarch Initiative's genesets: the GO terms core to a disease's or a cell type's."""

from __future__ import annotations

import importlib.util
import tomllib
from importlib.resources import files
from pathlib import Path

import pytest

from biogrounder.config import Settings
from biogrounder.models import Annotation, FailedLookup
from biogrounder.pipeline import Engine

from .test_core import run

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def own_knowledge_folder(knowledge_dir, fake_services):
    return knowledge_dir


def curated(curie: str, kind: str, codes: dict | None = None, broken: bool = False):
    async def go():
        engine = Engine(Settings())
        try:
            if broken:
                engine.sources.adapter("genesets")._read = lambda: "not a table"
            ann = Annotation(mention="x", kind=kind, curie=curie, codes=codes or {})
            gaps: list[FailedLookup] = []
            await engine.add_curated(ann, gaps)
            return ann, gaps
        finally:
            await engine.aclose()

    return run(go())


def test_a_cell_type_gets_the_processes_of_its_gene_sets():
    ann, gaps = curated("CL:0000182", "cell_type")
    assert not gaps and "genesets" in ann.sources
    first = ann.related[0]
    assert (first["id"], first["label"], first["source"]) == (
        "GO:0006805",
        "xenobiotic metabolic process",
        "genesets",
    )  # the one most of its gene sets share
    assert first["relation"] == "core to its curated gene sets" and first["gene_sets"] and len(ann.related) <= 8


def test_a_disease_is_found_by_its_mondo_code_and_shows_the_papers():
    ann, _ = curated("DOID:10652", "disease", {"MONDO": ["0004975"]})
    found = [r for r in ann.related if r["source"] == "genesets"]
    assert found[0]["label"] == "amyloid precursor protein catabolic process"
    assert all(p.startswith("PMID:") for r in found for p in r["references"])


def test_other_kinds_and_unknown_terms_get_nothing():
    for curie, kind in (("NCBIGene:1", "gene"), ("UBERON:0002107", "anatomy"), ("CL:9999999", "cell_type")):
        ann, gaps = curated(curie, kind)
        assert not ann.related and not gaps


def test_a_file_that_does_not_read_is_said():
    ann, gaps = curated("CL:0000182", "cell_type", broken=True)
    assert not ann.related and [g.source for g in gaps] == ["genesets"]


def test_a_quote_mark_in_a_label_is_just_a_character():
    table = (
        "# about\n"
        "context_id\tcontext_label\tgo_id\tgo_label\taspect\tconfidence\tgene_sets\tpmids\n"
        'CL:1\tcell\tGO:1\t"unclosed label\tbiological_process\thigh\tA\t\n'
        "CL:2\tother\tGO:2\tplain\tbiological_process\thigh\tB\tPMID:1\n"
    )

    async def go():
        engine = Engine(Settings())
        try:
            adapter = engine.sources.adapter("genesets")
            adapter._read = lambda: table
            return await adapter.for_term("CL:1"), await adapter.for_term("CL:2")
        finally:
            await engine.aclose()

    one, two = run(go())
    assert one[0]["label"] == '"unclosed label' and two[0]["label"] == "plain"


def test_the_file_carries_its_licence_and_where_it_is_from():
    data = files("biogrounder") / "data"
    first = (data / "genesets.tsv").read_text(encoding="utf-8").split("\n", 1)[0]
    assert "Monarch Initiative (MIT): commit " in first
    licence = (data / "genesets.LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in licence and "github.com/monarch-initiative/genesets" in licence
    build = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]["build"]
    assert build["targets"]["wheel"]["packages"] == ["src/biogrounder"]  # so the data folder is in the package


def test_the_table_is_made_of_core_terms_only():
    spec = importlib.util.spec_from_file_location("update_genesets", REPO / "scripts" / "update_genesets.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    def core(go: str, category: str, confidence: str, *evidence: dict) -> dict:
        term = {"id": go, "label": "a\tb"}
        return {"term": term, "aspect": "biological_process", "category": category, "confidence": confidence} | (
            {"evidence": list(evidence)} if evidence else {}
        )

    cell = {"context_type": "cell_type", "term": {"id": "CL:1", "label": "cell"}}
    organ = {"context_type": "anatomical_structure", "term": {"id": "UBERON:1", "label": "organ"}}
    says = {"reference": "PMID:1", "supports": "SUPPORT"}
    against = {"reference": "PMID:2", "supports": "REFUTE"}
    sets = [
        {
            "gene_set_id": "A",
            "contexts": [cell, cell, organ],
            "associations": [core("GO:1", "core_process", "low", says, against)],
        },
        {
            "gene_set_id": "B",
            "contexts": [cell],
            "associations": [core("GO:1", "core_process", "high"), core("GO:2", "nonspecific", "high")],
        },
        {"gene_set_id": "C"},
    ]
    assert script.rows_of(sets) == [["CL:1", "cell", "GO:1", "a b", "biological_process", "high", "A|B", "PMID:1"]]
