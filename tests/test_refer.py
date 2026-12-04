"""The front door: "what does this description refer to?" - medical codes, identifiers written in the
text, grouped answers, literature connections (PubTator3) and background text scans."""

from __future__ import annotations

import asyncio

from description_to_ontology_plus_mcp.config import Settings
from description_to_ontology_plus_mcp.identifiers import cas_ok, codes_from_xrefs
from description_to_ontology_plus_mcp.pipeline import Engine


def run(coro):
    return asyncio.run(coro)


def test_codes_from_xrefs_groups_by_system(knowledge_dir):
    systems = Engine(Settings()).store.config["code_systems"]
    codes = codes_from_xrefs(
        [
            "OMIM:310200",
            "Orphanet:98896",
            "ICD10CM:G71.01",
            "MESH:D020388",
            "UMLS:C0013264",
            "SCTID:76670001",
            "DOID:11723",
            "OMIM:310200",
            "nonsense",
            "NOPE:1",
        ],
        systems,
    )
    assert codes["OMIM"] == ["310200"]  # de-duplicated
    assert codes["ICD-10-CM"] == ["G71.01"] and codes["MeSH"] == ["D020388"] and codes["UMLS"] == ["C0013264"]
    assert codes["SNOMED CT"] == ["76670001"] and codes["Orphanet"] == ["98896"]
    assert "NOPE" not in str(codes)


def test_cas_check_digit():
    assert cas_ok("60-18-4")  # L-tyrosine
    assert cas_ok("7732-18-5")  # water
    assert not cas_ok("60-18-5")
    assert not cas_ok("2024-01-1")  # a date-like string with a wrong check digit


def test_identifiers_written_in_text_are_found_and_resolved(knowledge_dir, fake_services):
    text = (
        "Patients (OMIM 310200; ICD-10 G71.01) carry DMD variants; see HGNC:2928 / ENSG00000198947. "
        "Unrelated: CFTR rs113993960. Tyrosine (CAS 60-18-4) but not 60-18-5. MONDO:0010679. PMID 12345678."
    )

    async def go():
        engine = Engine(Settings())
        res = (await engine.identify(text))["identifiers"]
        await engine.aclose()
        return {i["id"]: i for i in res}

    ids = run(go())
    assert ids["OMIM:310200"]["refers_to"]["curie"] == "MONDO:0010679"
    icd = ids["ICD10CM:G71.01"]["refers_to"]
    assert icd["curie"] == "MONDO:0010679" and "parent code G71" in icd["note"]
    assert ids["HGNC:2928"]["refers_to"]["curie"] == "NCBIGene:1756"
    assert ids["ENSEMBL:ENSG00000198947"]["refers_to"]["curie"] == "NCBIGene:1756"
    assert ids["dbSNP:rs113993960"]["refers_to"]["label"] == "rs113993960 (CFTR)"
    assert ids["CAS:60-18-4"]["refers_to"]["curie"] == "CHEBI:17895"  # the neutral form, not the zwitterion
    assert "CAS:60-18-5" not in ids  # failed the check digit
    assert ids["MONDO:0010679"]["refers_to"]["label"] == "Duchenne muscular dystrophy"
    assert ids["PMID:12345678"]["refers_to"]["note"].startswith("recognised")
    starts = [i["start"] for i in ids.values()]
    assert starts == sorted(starts)  # text order


def test_recorded_analysis_carries_codes_and_a_grouped_answer(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(
            "DMD mutations (OMIM 310200) cause Duchenne muscular dystrophy.",
            "s",
            "f",
            "m",
            "w",
            [],
            [
                {
                    "mention": "Duchenne muscular dystrophy",
                    "kind": "disease",
                    "curie": "MONDO:0010679",
                    "confidence": 0.95,
                },
                {"mention": "DMD", "kind": "gene", "curie": "NCBIGene:1756", "confidence": 0.95},
            ],
        )
        await engine.aclose()
        return res

    res = run(go())
    disease, gene = res.annotations
    assert disease.codes["OMIM"] == ["310200"] and disease.codes["ICD-10-CM"] == ["G71.01"]
    assert disease.codes["Disease Ontology"] == ["11723"]
    assert gene.codes.get("HGNC") == ["2928"]
    refs = res.references()
    assert [r["id"] for r in refs["diseases"]] == ["MONDO:0010679"]
    assert [r["id"] for r in refs["genes"]] == ["NCBIGene:1756"]
    assert refs["identifiers written in the text"][0]["found"].startswith("OMIM")


def test_every_term_lists_its_own_id_and_monarch_codes_and_links(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(
            "DMD mutations cause Duchenne muscular dystrophy.",
            "s",
            "f",
            "m",
            "w",
            [],
            [
                {
                    "mention": "Duchenne muscular dystrophy",
                    "kind": "disease",
                    "curie": "MONDO:0010679",
                    "confidence": 0.95,
                },
                {"mention": "DMD", "kind": "gene", "curie": "NCBIGene:1756", "confidence": 0.95},
            ],
        )
        await engine.aclose()
        return res

    res = run(go())
    disease, gene = res.annotations
    assert disease.codes["MONDO"] == ["0010679"]  # its own ID, not only its cross-references
    assert disease.codes["NANDO"] == ["1200488"] and "C75482" in disease.codes["NCI Thesaurus"]  # from Monarch
    assert [r for r in disease.related if r["source"] == "monarch"] == [
        {"relation": "caused by", "id": "HGNC:2928", "label": "DMD", "source": "monarch"}
    ]
    # Curated Monarch tables add medical actions (MAxO annotations) and the DisMech mechanism page.
    actions = [r for r in disease.related if r["source"] == "maxo-annotations"]
    assert actions[0] == {
        "relation": "treats",
        "id": "MAXO:0000011",
        "label": "physical therapy",
        "source": "maxo-annotations",
        "for_phenotype": "HP:0001324",
        "evidence": "TAS",
        "reference": "PMID:20301468",
    }
    [mech] = [r for r in disease.related if r["source"] == "dismech"]
    assert mech["id"].startswith("https://dismech.monarchinitiative.org/") and mech["references"] == [
        "PMID:3319190",
        "PMID:2482925",
    ]
    assert {"monarch", "maxo-annotations", "dismech"} <= set(disease.sources)
    assert "monarch" in disease.sources
    assert gene.codes["NCBI Gene"] == ["1756"] and gene.codes["UniProt"] == ["P11532"]
    assert "300377" in gene.codes["OMIM"]  # the gene's own OMIM number, from Monarch
    assert [r["id"] for r in gene.related] == ["MONDO:0010679", "MONDO:0010311"]  # the diseases DMD causes
    assert res.references()["genes"][0]["related"][1]["label"] == "Becker muscular dystrophy"


def test_monarch_being_down_never_breaks_an_analysis(knowledge_dir, fake_services):
    from httpx import Response

    fake_services.get(url__regex=r"https://api-v3\.monarchinitiative\.org/v3/api/entity/.*").mock(
        return_value=Response(404)
    )

    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(
            "Duchenne muscular dystrophy.",
            "s",
            "f",
            "m",
            "w",
            [],
            [
                {
                    "mention": "Duchenne muscular dystrophy",
                    "kind": "disease",
                    "curie": "MONDO:0010679",
                    "confidence": 0.95,
                }
            ],
        )
        await engine.aclose()
        return res

    [disease] = run(go()).annotations
    assert disease.codes["MONDO"] == ["0010679"] and disease.codes["OMIM"] == ["310200"]
    assert [r for r in disease.related if r["source"] == "monarch"] == []


def test_literature_connections_between_grounded_terms(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(
            "DMD mutations cause Duchenne muscular dystrophy.",
            "s",
            "f",
            "m",
            "w",
            [],
            [
                {
                    "mention": "Duchenne muscular dystrophy",
                    "kind": "disease",
                    "curie": "MONDO:0010679",
                    "confidence": 0.95,
                },
                {"mention": "DMD", "kind": "gene", "curie": "NCBIGene:1756", "confidence": 0.95},
            ],
        )
        lit = await engine.connect_run(res.run_id)
        saved = engine.store.get_run(res.run_id)
        await engine.aclose()
        return lit, saved

    lit, saved = run(go())
    [c] = lit["connections"]
    assert (c["subject_id"], c["relation"], c["object_id"], c["publications"]) == (
        "NCBIGene:1756",
        "cause",
        "MONDO:0010679",
        812,
    )
    assert c["example_papers"][0]["pmid"] == 1
    assert "not curated" in lit["note"]
    assert saved.literature_connections == lit["connections"]  # stored on the run


def test_front_door_in_client_mode_gives_the_ai_what_it_needs(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        out = await engine.what_does_this_refer_to("Boys with Duchenne muscular dystrophy (OMIM 310200).")
        await engine.aclose()
        return out

    out = run(go())
    assert out["mode"].startswith("client")
    assert out["identifiers_in_text"][0]["refers_to"]["curie"] == "MONDO:0010679"
    assert "examples" in out["context"] or "guidelines" in out["context"]
    assert out["outside_scan"]["scan_id"]  # PubTator's text annotator is active by default
    assert any("record_analysis" in s for s in out["steps"])


def test_background_scan_polls_pubtator(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        first = await engine.scan_text("DMD is mutated in Duchenne muscular dystrophy, rs123456789.", wait_seconds=0)
        assert first["status"] == "running"
        done = await engine.scan_result(first["scan_id"], wait_seconds=5)
        missing = await engine.scan_result("nope")
        await engine.aclose()
        return done, missing

    done, missing = run(go())
    assert done["status"] == "done" and done["annotators"] == ["pubtator_text"]
    by_text = {h["text"]: h for h in done["hints"]}
    assert by_text["DMD"]["curie"] == "NCBIGene:1756"
    assert by_text["Duchenne muscular dystrophy"]["curie"] == "MONDO:0010679"  # MeSH bridged to MONDO
    assert fake_services.pubtator_text.polls >= 3  # it waited through both kinds of 'not ready'
    assert "error" in missing
