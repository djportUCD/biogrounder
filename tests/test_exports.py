"""Phenopacket and OMOP exports of a saved run."""

from __future__ import annotations

import asyncio

from biogrounder.config import Settings
from biogrounder.omop import map_with_athena, run_to_omop, to_csv
from biogrounder.phenopacket import run_to_phenopacket
from biogrounder.pipeline import Engine

TEXT = "Duchenne muscular dystrophy, caused by mutations in DMD, gives proximal muscle weakness."


def _run(annotations):
    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(TEXT, "s", "f", "m", "w", [], annotations)
        await engine.aclose()
        return res

    return asyncio.run(go())


DUCHENNE = [
    {"mention": "Duchenne muscular dystrophy", "kind": "disease", "curie": "MONDO:0010679", "confidence": 0.95},
    {"mention": "DMD", "kind": "gene", "curie": "NCBIGene:1756", "confidence": 0.95},
    {
        "mention": "proximal muscle weakness",
        "kind": "phenotype",
        "curie": "HP:0003701",
        "confidence": 0.95,
        "evidence": "gives proximal muscle weakness",
    },
]


def test_a_run_becomes_a_phenopacket(knowledge_dir, fake_services):
    run = _run(DUCHENNE)
    out = run_to_phenopacket(run)
    pp = out["phenopacket"]
    assert pp["id"] == run.run_id and pp["subject"]["id"]
    feature = pp["phenotypicFeatures"][0]
    assert feature["type"]["id"] == "HP:0003701"
    assert feature["evidence"][0]["evidenceCode"]["id"].startswith("ECO:")
    assert feature["evidence"][0]["reference"]["description"] == "gives proximal muscle weakness"
    assert pp["diseases"] == [{"term": {"id": "MONDO:0010679", "label": "Duchenne muscular dystrophy"}}]
    diagnosis = pp["interpretations"][0]["diagnosis"]
    assert diagnosis["disease"]["id"] == "MONDO:0010679"
    gene = diagnosis["genomicInterpretations"][0]
    assert gene["interpretationStatus"] == "CANDIDATE" and gene["gene"]["valueId"] == "NCBIGene:1756"
    meta = pp["metaData"]
    assert meta["phenopacketSchemaVersion"] == "2.0" and meta["createdBy"].startswith("biogrounder")
    resources = {r["namespacePrefix"]: r for r in meta["resources"]}
    assert {"HP", "MONDO", "NCBIGene", "ECO"} <= set(resources)
    assert all(set(r) == {"id", "name", "url", "version", "namespacePrefix", "iriPrefix"} for r in resources.values())
    assert out["left_out"] == []


def test_genes_without_a_disease_are_left_out_not_misplaced(knowledge_dir, fake_services):
    out = run_to_phenopacket(_run(DUCHENNE[1:]))
    assert "interpretations" not in out["phenopacket"]
    assert [x["id"] for x in out["left_out"]] == ["NCBIGene:1756"]
    assert "NCBIGene" not in {r["namespacePrefix"] for r in out["phenopacket"]["metaData"]["resources"]}


def test_a_run_becomes_omop_source_to_concept_rows(knowledge_dir, fake_services):
    run = _run(DUCHENNE)
    out = run_to_omop(run)
    rows = out["source_to_concept_map"]
    by_vocab = {(r["source_vocabulary_id"], r["source_code"]) for r in rows}
    assert ("Mondo", "MONDO:0010679") in by_vocab and ("HPO", "HP:0003701") in by_vocab
    assert all(r["target_concept_id"] == 0 for r in rows)
    assert {x["id"] for x in out["not_exported"]} == {"NCBIGene:1756"}  # genes have no OMOP condition code
    header = to_csv(rows).splitlines()[0].split("\t")
    assert header[0] == "source_code" and "biogrounder_id" not in header and len(header) == 9


def test_omop_concept_ids_come_from_the_users_athena_download(knowledge_dir, fake_services, tmp_path):
    run = _run(DUCHENNE)
    concept = (
        "concept_id\tconcept_name\tdomain_id\tvocabulary_id\tconcept_class_id\tstandard_concept\tconcept_code\t"
        "valid_start_date\tvalid_end_date\tinvalid_reason\n"
        "900001\tDuchenne muscular dystrophy\tCondition\tMondo\tDisease\t\tMONDO:0010679\t19700101\t20991231\t\n"
        "4001\tDuchenne muscular dystrophy\tCondition\tSNOMED\tDisorder\tS\t76670001\t19700101\t20991231\t\n"
        "900002\tProximal muscle weakness\tCondition\tHPO\tPhenotype\tS\tHP:0003701\t19700101\t20991231\t\n"
    )
    rel = (
        "concept_id_1\tconcept_id_2\trelationship_id\tvalid_start_date\tvalid_end_date\tinvalid_reason\n"
        "900001\t4001\tMaps to\t19700101\t20991231\t\n"
    )
    (tmp_path / "CONCEPT.csv").write_text(concept, encoding="utf-8")
    (tmp_path / "CONCEPT_RELATIONSHIP.csv").write_text(rel, encoding="utf-8")
    rows = {r["source_code"]: r for r in map_with_athena(run_to_omop(run), tmp_path)["source_to_concept_map"]}
    assert rows["MONDO:0010679"]["source_concept_id"] == 900001
    assert rows["MONDO:0010679"]["target_concept_id"] == 4001  # through "Maps to" to the standard SNOMED concept
    assert rows["MONDO:0010679"]["target_vocabulary_id"] == "SNOMED"
    assert rows["HP:0003701"]["target_concept_id"] == 900002  # already standard: maps to itself


def test_what_cannot_be_exported_is_listed_not_dropped(knowledge_dir, fake_services):
    run = _run(
        [
            *DUCHENNE,
            {"mention": "sarcolemma", "kind": "cellular_component", "curie": "GO:0042383", "confidence": 0.9},
        ]
    )
    run.annotations[0].id_check = "obsolete"  # as if the disease ID had been retired since
    pp = run_to_phenopacket(run)
    why = {x["id"]: x["why"] for x in pp["left_out"]}
    assert "obsolete" in why["MONDO:0010679"] and "cellular_component" in why["GO:0042383"]
    omop = run_to_omop(run)
    assert "obsolete" in {x["id"]: x["why"] for x in omop["not_exported"]}["MONDO:0010679"]
    assert all(r["target_vocabulary_id"] == "None" for r in omop["source_to_concept_map"])  # CDM: NOT NULL
