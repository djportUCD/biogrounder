"""Outside sources: the catalogue, each adapter's parsing, grounding with helpers, keys."""

from __future__ import annotations

import asyncio
import json

import yaml

from description_to_ontology_plus_mcp import credentials
from description_to_ontology_plus_mcp.cli import main as cli_main
from description_to_ontology_plus_mcp.config import Settings
from description_to_ontology_plus_mcp.models import Mention
from description_to_ontology_plus_mcp.pipeline import Engine
from description_to_ontology_plus_mcp.sources import iri_to_curie


def run(coro):
    return asyncio.run(coro)


def test_catalogue_describes_every_source_and_explains_missing_keys(knowledge_dir):
    engine = Engine(Settings())
    cat = {s["id"]: s for s in engine.list_sources()}
    assert {
        "ols",
        "mygene",
        "mydisease",
        "monarch",
        "mychem",
        "reactome",
        "ncbi_taxonomy",
        "pubtator",
        "bioportal",
        "uniprot",
    } <= set(cat)
    for s in cat.values():
        assert s["helps_with"], s["id"]  # every entry says what it is for
    assert cat["mydisease"]["active"] is True
    assert cat["uniprot"]["active"] is False and "disabled" in cat["uniprot"]["reason"]
    bp = cat["bioportal"]
    assert bp["active"] is False and bp["reason"] == "needs an API key"
    assert bp["how_to_enable"]["store_it"] == "description-to-ontology-plus-mcp keys set bioportal"
    assert "chat" in bp["how_to_enable"]["important"]
    assert engine.status()["sources"]["bioportal"] == "needs an API key"


def test_helpers_agree_and_foreign_ontologies_are_filtered(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        [dmd] = await engine.ground(
            [Mention(text="Duchenne muscular dystrophy", kind="disease", query="Duchenne muscular dystrophy")]
        )
        top = dmd.candidates[0]
        assert top.curie == "MONDO:0010679"
        # Found by OLS, MyDisease, Monarch, and PubTator (MeSH D020388 bridged to MONDO).
        assert {"ols", "mydisease", "monarch", "pubtator"} <= set(top.source.split(","))
        assert "MESH:D020388" in top.xrefs
        [weak] = await engine.ground([Mention(text="muscle weakness", kind="phenotype", query="muscle weakness")])
        # Monarch offered a zebrafish (ZP) term; the phenotype kind only allows HP and MP.
        assert all(not c.curie.startswith("ZP:") for c in weak.candidates)
        await engine.aclose()

    run(go())


def test_reactome_pathways_are_grounded_and_verified(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        [g] = await engine.ground(
            [Mention(text="thyroid hormone synthesis", kind="pathway", query="thyroid hormone synthesis")]
        )
        cand = next(c for c in g.candidates if c.curie == "Reactome:R-HSA-209968")
        assert cand.label == "Thyroxine biosynthesis"  # HTML highlighting stripped
        res = await engine.record_client_analysis(
            "Thyroid hormone synthesis.",
            "s",
            "f",
            "m",
            "w",
            [],
            [
                {
                    "mention": "thyroid hormone synthesis",
                    "kind": "pathway",
                    "curie": "Reactome:R-HSA-209968",
                    "confidence": 0.9,
                },
                {"mention": "made-up pathway", "kind": "pathway", "curie": "Reactome:R-HSA-0000001", "confidence": 0.9},
            ],
        )
        good, bad = res.annotations
        assert good.curie == "Reactome:R-HSA-209968" and good.label == "Thyroxine biosynthesis"
        assert bad.curie is None  # verified against Reactome, which does not know it
        assert (await engine.resolve("Reactome:R-HSA-209968")).label == "Thyroxine biosynthesis"
        await engine.aclose()

    run(go())


def test_ask_source(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        res = await engine.ask_source("ncbi_taxonomy", "bovine", "organism")
        assert [c["curie"] for c in res["candidates"]] == ["NCBITaxon:9913"]  # lineage Taxon elements ignored
        assert {"domestic cattle", "bovine"} <= set(res["candidates"][0]["synonyms"])
        res = await engine.ask_source("pubtator", "DMD", "gene")
        assert res["candidates"][0]["curie"] == "NCBIGene:1756"
        assert "(human)" in res["candidates"][0]["label"]  # enriched from MyGene
        assert "error" in await engine.ask_source("nope", "x")
        locked = await engine.ask_source("bioportal", "melanoma", "disease")
        assert "needs an API key" in locked["error"] and "keys set bioportal" in locked["how_to_enable"]["store_it"]
        await engine.aclose()

    run(go())


def test_stored_key_activates_bioportal_and_is_never_shown(knowledge_dir, fake_services, isolated_keys):
    where = credentials.set_key("bioportal", "  sekrit-123  \n")
    assert "key file" in where and json.loads(isolated_keys.read_text())["bioportal"] == "sekrit-123"

    async def go():
        engine = Engine(Settings())
        cat = {s["id"]: s for s in engine.list_sources()}
        assert cat["bioportal"]["active"] is True
        assert "sekrit" not in json.dumps(engine.list_sources()) + json.dumps(engine.status())
        scan = await engine.scan_text("Boys with Duchenne muscular dystrophy lose muscle.")
        assert scan["annotators"] == ["bioportal", "pubtator_text"]
        assert scan["hints"][0]["curie"] == "MONDO:0010679" and scan["hints"][0]["source"] == "bioportal"
        assert fake_services.bioportal.auth[-1] == "apikey token=sekrit-123"  # sent as a header, not in the URL
        await engine.aclose()

    run(go())
    assert credentials.delete_key("bioportal") and credentials.get_key("bioportal") == (None, None)


def test_env_var_key_wins(knowledge_dir, monkeypatch):
    credentials.set_key("bioportal", "from-file")
    monkeypatch.setenv("BIOPORTAL_API_KEY", "from-env")
    assert credentials.get_key("bioportal", "BIOPORTAL_API_KEY") == (
        "from-env",
        "environment variable BIOPORTAL_API_KEY",
    )


def test_cli_keys_set_reads_stdin_and_does_not_echo(knowledge_dir, monkeypatch, capsys, isolated_keys):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("cli-key-999\n"))
    cli_main(["keys", "set", "bioportal", "--stdin"])
    out = capsys.readouterr().out
    assert "cli-key-999" not in out and "Stored" in out
    assert json.loads(isolated_keys.read_text())["bioportal"] == "cli-key-999"
    cli_main(["keys", "list"])
    out = capsys.readouterr().out
    assert "bioportal" in out and "cli-key-999" not in out


def test_update_source_keeps_comments_and_enables_rest_json(knowledge_dir, fake_services):
    import respx
    from httpx import Response

    engine = Engine(Settings())
    before = (knowledge_dir / "sources.yaml").read_text(encoding="utf-8")
    assert engine.store.update_source("uniprot", {"enabled": True, "notes": "try for protein names"})
    after = (knowledge_dir / "sources.yaml").read_text(encoding="utf-8")
    assert after.startswith(before[: before.index("sources:")])  # header comments kept
    entry = next(s for s in yaml.safe_load(after)["sources"] if s["id"] == "uniprot")
    assert entry["enabled"] is True and entry["notes"] == "try for protein names"

    fake_services.get(url__regex=r"https://rest\.uniprot\.org/uniprotkb/search.*").mock(
        return_value=Response(
            200,
            json={
                "results": [
                    {
                        "primaryAccession": "P07202",
                        "proteinDescription": {"recommendedName": {"fullName": {"value": "Thyroid peroxidase"}}},
                        "genes": [{"geneName": {"value": "TPO"}}],
                    }
                ]
            },
        )
    )
    res = run(engine.ask_source("uniprot", "thyroid peroxidase", "gene"))
    c = res["candidates"][0]
    assert (c["curie"], c["label"], c["synonyms"]) == ("UniProtKB:P07202", "Thyroid peroxidase", ["TPO"])
    run(engine.aclose())
    assert respx  # imported for the fixture's router


def test_iri_to_curie():
    assert iri_to_curie("http://purl.obolibrary.org/obo/MONDO_0010679") == "MONDO:0010679"
    assert iri_to_curie("http://www.bioassayontology.org/bao#BAO_0002167") == "BAO:0002167"
    assert iri_to_curie("http://example.org/thing") is None
