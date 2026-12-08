"""Hits the real EBI OLS and MyGene.info services. Run with: pytest -m live"""

import asyncio

import pytest

from biogrounder.ols import OLSClient

pytestmark = pytest.mark.live


def test_live_ols_and_crosswalk():
    async def go():
        ols = OLSClient()
        hits = await ols.search("Duchenne muscular dystrophy", ["mondo"])
        assert hits[0].curie == "MONDO:0010679"
        assert "DOID:11723" in await ols.crosswalk("MONDO:0010679", "DOID")
        await ols.aclose()

    asyncio.run(go())


def test_live_seed_example_ids_exist():
    """Every ID in the bundled examples must still exist and not be obsolete, at the service that is its
    authority (OLS for ontology terms, MyGene for genes, Cellosaurus for cell lines, ...)."""
    from pathlib import Path

    from biogrounder.config import Settings
    from biogrounder.pipeline import Engine

    s = Settings()
    s.knowledge_dir = Path(__file__).resolve().parents[1] / "knowledge"

    async def go():
        engine = Engine(s)
        bad = []
        for ex in engine.store.list_examples():
            for curie in [c for a in ex.annotations for c in (a.curie, *a.acceptable)]:
                t = await engine.resolve(curie)
                if t is None or t.obsolete:
                    bad.append(f"{ex.id}: {curie}")
        await engine.aclose()
        return bad

    assert asyncio.run(go()) == []


def test_live_outside_sources_answer_as_expected():
    """Each outside helper still answers in the shape its adapter expects (catches API changes)."""
    from pathlib import Path

    from biogrounder.config import Settings
    from biogrounder.pipeline import Engine

    s = Settings()
    s.knowledge_dir = Path(__file__).resolve().parents[1] / "knowledge"

    async def go():
        e = Engine(s)
        checks = {
            ("mydisease", "Duchenne muscular dystrophy", "disease"): "MONDO:0010679",
            ("monarch", "Duchenne muscular dystrophy", "disease"): "MONDO:0010679",
            ("mychem", "L-tyrosine", "chemical"): "CHEBI:17895",
            ("ncbi_taxonomy", "bovine", "organism"): "NCBITaxon:9913",
            ("pubtator", "Nrf2", "gene"): "NCBIGene:4780",
            ("cellosaurus", "HepG2 cells", "cell_line"): "Cellosaurus:CVCL_0027",
        }
        bad = []
        for (src, q, kind), want in checks.items():
            res = await e.ask_source(src, q, kind)
            got = [c["curie"] for c in res.get("candidates", [])]
            if want not in got[:3]:
                bad.append(f"{src} '{q}': wanted {want}, got {got[:3]} {res.get('error', '')}")
        r = await e.ask_source("reactome", "KEAP1 NFE2L2 pathway", "pathway")
        if not any(c["curie"].startswith("Reactome:R-HSA-") for c in r.get("candidates", [])):
            bad.append(f"reactome: {r}")
        elif (await e.resolve(r["candidates"][0]["curie"])) is None:
            bad.append("reactome: could not verify its own ID")
        line = await e.resolve("Cellosaurus:CVCL_0023")
        if line is None or not any(x["relation"] == "disease of the donor" for x in line.related):
            bad.append(f"cellosaurus: A-549 came back without its origin: {line}")
        await e.aclose()
        return bad

    problems = asyncio.run(go())
    outages = [x for x in problems if "Error 5" in x or "Error 429" in x]  # their server, not our code
    if problems and len(outages) == len(problems):
        pytest.skip(f"outside service temporarily down: {outages[0]}")
    assert problems == []


def test_live_identifiers_and_literature_connections():
    """Real IDs written in a text resolve; PubTator3 connects a skin sensitiser, NRF2 and the disease."""
    from biogrounder.config import Settings
    from biogrounder.pipeline import Engine

    async def go():
        e = Engine(Settings())
        ids = {
            i["id"]: (i.get("refers_to") or {}).get("curie")
            for i in (
                await e.identify(
                    "Cystic fibrosis (OMIM 219700; ICD-10 E84.0) from CFTR (HGNC:1884); tyrosine CAS 60-18-4."
                )
            )["identifiers"]
        }
        lit = await e.literature_for_ids(["NCBIGene:4780", "MONDO:0006525", "CHEBI:16731"])
        await e.aclose()
        return ids, lit

    ids, lit = asyncio.run(go())
    assert ids["OMIM:219700"] == "MONDO:0009061" and ids["ICD10CM:E84.0"] == "MONDO:0009061"
    assert ids["HGNC:1884"] == "NCBIGene:1080" and ids["CAS:60-18-4"] == "CHEBI:17895"
    assert not lit["not_mapped"]
    if lit.get("warnings"):  # PubTator3 timed out or refused: their service, reported, not our bug
        pytest.skip("; ".join(lit["warnings"]))
    pairs = {(c["subject_id"], c["relation"], c["object_id"]) for c in lit["connections"]}
    assert ("CHEBI:16731", "cause", "MONDO:0006525") in pairs


def test_live_mondo_and_monarch_codes(knowledge_dir):
    """A disease lists its own MONDO ID; Monarch adds codes and the curated gene-disease links."""
    from biogrounder.config import Settings
    from biogrounder.pipeline import Engine

    async def go():
        e = Engine(Settings())
        res = await e.record_client_analysis(
            "CFTR mutations cause cystic fibrosis.",
            "s",
            "f",
            "m",
            "w",
            [],
            [
                {"mention": "cystic fibrosis", "kind": "disease", "curie": "MONDO:0009061", "confidence": 0.95},
                {"mention": "Duchenne", "kind": "disease", "curie": "DOID:11723", "confidence": 0.9},
                {"mention": "CFTR", "kind": "gene", "curie": "NCBIGene:1080", "confidence": 0.95},
            ],
        )
        await e.aclose()
        return res.annotations

    cf, dmd, cftr = asyncio.run(go())
    if "monarch" not in cf.sources:  # Monarch answered nothing (it returns 502s during outages)
        import httpx

        status = httpx.get("https://api-v3.monarchinitiative.org/v3/api/entity/MONDO:0009061", timeout=30).status_code
        if status >= 500:
            pytest.skip(f"Monarch is temporarily down ({status})")
    assert cf.codes["MONDO"] == ["0009061"] and "219700" in cf.codes["OMIM"]
    assert ("caused by", "HGNC:1884") in {(r["relation"], r["id"]) for r in cf.related}
    assert dmd.codes["MONDO"] == ["0010679"]  # grounded to DOID, still gets its MONDO code
    assert "MONDO:0009061" in {r["id"] for r in cftr.related} and cftr.codes["NCBI Gene"] == ["1080"]


def test_live_downloaded_sources_still_parse():
    """The files downloaded whole (MAxO annotations, DisMech, NAMO) still download and still parse:
    catches a moved file, a renamed column or a restructured schema."""
    from biogrounder.config import Settings
    from biogrounder.pipeline import Engine

    async def go():
        e = Engine(Settings())
        sizes = {
            sid: len(await e.sources.adapter(sid)._ensure_index()) for sid in ("maxo_annotations", "dismech", "namo")
        }
        namo = [c.curie for c in await e.sources.adapter("namo").search("organ-on-a-chip", "assay")]
        await e.aclose()
        return sizes, namo

    sizes, namo = asyncio.run(go())
    minimum = {"maxo_annotations": 100, "dismech": 1000, "namo": 10}  # about half of today's counts
    assert all(sizes[k] >= n for k, n in minimum.items()), sizes
    assert "namo:OrganOnChip" in namo


def test_live_benchmark_corpora_still_parse(tmp_path, monkeypatch):
    """BC5CDR and the pinned CRAFT release still download and parse into documents with gold mentions."""
    import httpx

    from biogrounder.benchmarks import CRAFT_ONTOLOGIES, load_bc5cdr, load_craft

    monkeypatch.setenv("BIOGROUNDER_BENCHMARK_DIR", str(tmp_path))

    async def go():
        async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
            return await load_bc5cdr(client, "test"), await load_craft(client, "test", docs=1)

    bc5, craft = asyncio.run(go())
    assert len(bc5) == 500 and sum(len(d.mentions) for d in bc5) > 9000
    kinds = {m.kind for m in craft[0].mentions}
    assert len(craft) == 1 and len(kinds) >= 5 and kinds <= {k for k, *_ in CRAFT_ONTOLOGIES.values()}, kinds
