"""Literature connections (PubTator3): mapping our IDs to PubTator entities and back, direction,
merging the two directions of symmetric relations, evidence floors, and one-hop neighbours."""

from __future__ import annotations

import asyncio

from description_to_ontology_plus_mcp.config import Settings
from description_to_ontology_plus_mcp.pipeline import Engine

TERMS = [
    {"curie": "MONDO:0011122", "label": "obesity", "kind": "disease", "codes": {"MeSH": ["D009765"]}},
    {"curie": "HP:0001513", "label": "Obesity", "kind": "phenotype"},  # the same PubTator entity
    {"curie": "NCBIGene:3952", "label": "LEP (human): leptin", "kind": "gene", "ontology": "ncbigene"},
    {"curie": "CHEBI:6801", "label": "metformin", "kind": "chemical", "codes": {"MeSH": ["D008687"]}},
    {"curie": "CHEBI:15365", "label": "acetylsalicylic acid", "kind": "chemical"},  # MeSH only via MyChem
    {"curie": "GO:0006096", "label": "glycolysis", "kind": "biological_process"},  # PubTator has no processes
]


def connect(terms):
    async def go():
        engine = Engine(Settings())
        out = await engine.literature_connections(terms)
        await engine.aclose()
        return out

    return asyncio.run(go())


def test_entities_are_mapped_forward_including_symbol_genes_and_chemical_mesh(knowledge_dir, fake_services):
    out = connect(TERMS)
    ents = {e["pubtator_id"]: e for e in out["entities"]}
    assert ents["@GENE_LEP"]["matched_by"] == "symbol"  # human LEP, though PubTator shows the mouse Gene ID
    assert ents["@CHEMICAL_Aspirin"]["matched_by"] == "MeSH"  # ChEBI has no MeSH; MyChem supplies it
    assert ents["@DISEASE_Obesity"]["curies"] == ["MONDO:0011122", "HP:0001513"]  # two of ours, one entity
    assert out["not_covered"] == ["GO:0006096"] and out["not_mapped"] == [] and out["skipped_over_limit"] == []


def test_connections_are_merged_directed_only_for_chemicals_and_floored(knowledge_dir, fake_services):
    out = connect(TERMS)
    assert all(e1 != e2 for e1, e2, _ in fake_services.relation_calls)  # never an entity with itself
    first, second = out["connections"]
    # Both directions of 'associate' merged into one, the larger count kept; listed gene first.
    assert (first["subject_id"], first["relation"], first["object_id"], first["publications"]) == (
        "NCBIGene:3952",
        "associate",
        "MONDO:0011122",
        5000,
    )
    assert first["directed"] is False and first["object_ids"] == ["MONDO:0011122", "HP:0001513"]
    # A chemical acting on a disease keeps PubTator's direction.
    assert (second["subject_id"], second["relation"], second["object_id"], second["directed"]) == (
        "CHEBI:6801",
        "treat",
        "MONDO:0011122",
        True,
    )
    assert out["below_min_publications"] == 1  # 'obesity stimulate LEP' in 2 papers is left out
    # Example papers are for that relation type, not every paper on the pair.
    assert second["example_papers"][0]["journal"] == "relations:treat|@CHEMICAL_Metformin|@DISEASE_Obesity"
    assert "not curated" in out["note"] and "pooled across species" in out["note"]


def test_terms_over_the_limit_are_reported_as_skipped_not_unmapped(knowledge_dir, fake_services):
    (knowledge_dir / "config.yaml").write_text(
        (knowledge_dir / "config.yaml").read_text(encoding="utf-8").replace("max_entities: 8", "max_entities: 1"),
        encoding="utf-8",
    )
    out = connect(TERMS)
    assert [e["pubtator_id"] for e in out["entities"]] == ["@GENE_LEP"]  # genes go first
    assert "MONDO:0011122" in out["skipped_over_limit"] and not out["not_mapped"]


def test_neighbours_one_hop_both_directions_mapped_back(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        out = await engine.literature_neighbours("MONDO:0010679", "gene")
        bad = await engine.literature_neighbours("MONDO:0010679", "pathway")
        await engine.aclose()
        return out, bad

    out, bad = asyncio.run(go())
    rows = [(n["relation"], n["publications"], n["neighbour"].get("curie")) for n in out["neighbours"]]
    assert rows == [("associate", 2977, "NCBIGene:1756"), ("inhibit", 642, "NCBIGene:1756")]  # UTRN (1 paper) left out
    assert all(n["subject_id"] == "NCBIGene:1756" and n["object_id"] == "MONDO:0010679" for n in out["neighbours"])
    assert not any(n["directed"] for n in out["neighbours"])  # disease -> gene direction is not meaningful
    assert "error" in bad


def test_a_failed_query_is_reported_not_silent(knowledge_dir, fake_services, monkeypatch):
    from description_to_ontology_plus_mcp.sources import PubTatorLiterature, SourceError

    real = PubTatorLiterature.relations

    async def flaky(self, e1, e2, rel_type=None):
        if "@CHEMICAL_Metformin" in (e1, e2):
            raise SourceError("pubtator: ReadTimeout")
        return await real(self, e1, e2, rel_type)

    monkeypatch.setattr(PubTatorLiterature, "relations", flaky)
    out = connect(TERMS)
    assert [c["relation"] for c in out["connections"]] == ["associate"]  # the other pair still answered
    assert any("CHEBI:6801" in w and "ReadTimeout" in w for w in out["warnings"])
