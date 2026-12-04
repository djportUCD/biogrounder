"""Public benchmarks (BC5CDR, CRAFT): parsing the corpora and scoring grounding against the experts' IDs.
Miniature copies of each corpus stand in for the real downloads."""

from __future__ import annotations

import asyncio

import pytest
from httpx import Response
from pydantic import TypeAdapter

from biogrounder import benchmarks
from biogrounder.config import Settings
from biogrounder.outputs import BenchmarkOut
from biogrounder.pipeline import Engine

PUBTATOR = (
    "100|t|Duchenne muscular dystrophy and sarcolemma damage.\n"
    "100|a|Ocular and auditory toxicity was seen.\n"
    "100\t0\t27\tDuchenne muscular dystrophy\tDisease\tD020388\n"
    "100\t52\t79\tOcular and auditory toxicity\tDisease\tD014786|D006311\tOcular toxicity|auditory toxicity\n"
    "100\t32\t42\tsarcolemma\tChemical\t-1\n"
    "100\tCID\tD000001\tD020388\n"
    "\n"
    "200|t|Muscle weakness in DMD.\n"
    "200|a|\n"
    "200\t0\t15\tMuscle weakness\tDisease\tD018908\n"
)
CRAFT_IDS = "11532192\n"
CRAFT_TEXT = "Duchenne muscular dystrophy affects the sarcolemma of muscle cells."
CRAFT_MONDO = """<?xml version="1.0" encoding="UTF-8"?>
<knowtator-project><document id="11532192" text-file="11532192.txt">
  <annotation id="a1"><class id="http://purl.obolibrary.org/obo/MONDO_0010679" label="'Duchenne muscular dystrophy'"/>
    <span id="s1" start="0" end="27">Duchenne muscular dystrophy</span></annotation>
</document></knowtator-project>"""
CRAFT_GO_CC = """<?xml version="1.0" encoding="UTF-8"?>
<knowtator-project><document id="11532192" text-file="11532192.txt">
  <annotation id="a2"><class id="http://purl.obolibrary.org/obo/GO_0042383" label="sarcolemma"/>
    <span id="s2" start="40" end="50">sarcolemma</span></annotation>
  <annotation id="a3"><class id="http://craftcorpus.org/CRAFT_protein" label="ext"/>
    <span id="s3" start="54" end="60">muscle</span></annotation>
</document></knowtator-project>"""
CRAFT_UBERON = """<?xml version="1.0" encoding="UTF-8"?>
<annotations textSource="11532192.txt">
  <annotation><mention id="m1" /><span start="54" end="60" /><spannedText>muscle</spannedText></annotation>
  <classMention id="m1"><mentionClass id="UBERON:0002385">muscle tissue</mentionClass></classMention>
</annotations>"""


@pytest.fixture
def corpora(fake_services, tmp_path, monkeypatch):
    monkeypatch.setenv("BIOGROUNDER_BENCHMARK_DIR", str(tmp_path / "bench"))
    fake_services.get(url__regex=r"https://ftp\.ncbi\.nlm\.nih\.gov/pub/lu/BC5CDR/.*").mock(
        return_value=Response(200, text=PUBTATOR)
    )
    craft = r"https://raw\.githubusercontent\.com/lhunter-lab/CRAFT/v5\.2\.0/"
    fake_services.get(url__regex=craft + r"articles/ids/.*").mock(return_value=Response(200, text=CRAFT_IDS))
    fake_services.get(url__regex=craft + r"articles/txt/.*").mock(return_value=Response(200, text=CRAFT_TEXT))
    fake_services.get(url__regex=craft + r"concept-annotation/MONDO/.*").mock(
        return_value=Response(200, text=CRAFT_MONDO)
    )
    fake_services.get(url__regex=craft + r"concept-annotation/GO/GO_CC/.*").mock(
        return_value=Response(200, text=CRAFT_GO_CC)
    )
    fake_services.get(url__regex=craft + r"concept-annotation/UBERON/.*").mock(
        return_value=Response(200, text=CRAFT_UBERON)
    )
    return fake_services


def test_pubtator_parsing_keeps_composites_and_drops_unlinked_mentions():
    docs = benchmarks.parse_pubtator(PUBTATOR)
    assert [d.id for d in docs] == ["100", "200"]
    assert docs[0].text.startswith("Duchenne muscular dystrophy and sarcolemma damage. Ocular")
    ids = [m.ids for m in docs[0].mentions]
    assert ids == [["MESH:D020388"], ["MESH:D014786", "MESH:D006311"]]  # the -1 mention and the CID line are gone


def test_craft_reads_both_annotation_formats_and_skips_extension_classes():
    two = benchmarks.parse_knowtator2(CRAFT_GO_CC, "cellular_component")
    assert [(m.text, m.ids) for m in two] == [("sarcolemma", ["GO:0042383"])]
    old = benchmarks.parse_knowtator(CRAFT_UBERON, "anatomy")
    assert [(m.text, m.ids, m.start, m.end) for m in old] == [("muscle", ["UBERON:0002385"], 54, 60)]


def test_bc5cdr_normalize_scores_against_mesh_through_cross_references(knowledge_dir, corpora):
    async def go():
        engine = Engine(Settings())
        report = await benchmarks.run_benchmark(engine, "bc5cdr", mentions=10)
        await engine.aclose()
        return report

    report = asyncio.run(go())
    assert report["corpus"] == "bc5cdr" and report["documents_read"] == 2
    rows = {m["text"]: m for m in report["misses"]}
    assert "Duchenne muscular dystrophy" not in rows  # MONDO:0010679 carries MESH:D020388: a hit
    assert report["by_kind"]["disease"]["phrases"] == 3
    assert report["accuracy_at_1"] == round(1 / 3, 3)
    schema = TypeAdapter(BenchmarkOut)  # the MCP tool's output schema describes the report unchanged
    assert schema.dump_python(schema.validate_python(report), mode="json") == report


def test_craft_normalize_compares_ontology_ids_directly(knowledge_dir, corpora):
    async def go():
        engine = Engine(Settings())
        report = await benchmarks.run_benchmark(engine, "craft", docs=1, ontologies=["MONDO", "GO_CC", "UBERON"])
        await engine.aclose()
        return report

    report = asyncio.run(go())
    assert report["by_kind"]["disease"]["accuracy_at_1"] == 1.0
    assert report["by_kind"]["cellular_component"]["accuracy_at_1"] == 1.0
    assert report["by_kind"]["anatomy"]["phrases"] == 1


def test_full_mode_needs_a_model(knowledge_dir, corpora):
    async def go():
        engine = Engine(Settings())
        try:
            with pytest.raises(ValueError, match="server-side model"):
                await benchmarks.run_benchmark(engine, "bc5cdr", mode="full")
        finally:
            await engine.aclose()

    asyncio.run(go())


def test_spelling_variants_count_as_the_name_but_lookalike_substances_do_not():
    from biogrounder.grounding import _same_spelling

    for a, b in [
        ("indometacin", "indomethacin"),
        ("aciclovir", "acyclovir"),
        ("haemolytic anaemia", "hemolytic anemia"),
    ]:
        assert _same_spelling(a, b), (a, b)
    for a, b in [("insulin", "inulin"), ("cortisol", "cortisone"), ("heparin", "heparan")]:
        assert not _same_spelling(a, b), (a, b)


def test_an_exact_synonym_is_found_even_when_relevance_search_misses_it(knowledge_dir, fake_services):
    from biogrounder.models import Mention

    async def go():
        engine = Engine(Settings())
        # The recorded relevance search knows nothing for 'dmd'; only the exact pass (synonym 'DMD') finds it.
        [g] = await engine.ground([Mention(text="DMD", kind="disease", query="DMD")])
        await engine.aclose()
        return g

    g = asyncio.run(go())
    assert g.candidates and g.candidates[0].curie == "MONDO:0010679"


def test_ols_ranks_distinct_terms_and_keeps_to_the_limit(knowledge_dir, fake_services):
    """The exact pass and the relevance search return the same term: it counts once, the next term is
    second (score 0.5), and the answer never exceeds the rows asked for."""
    from biogrounder.ols import OLSClient

    async def go():
        ols = OLSClient()
        hits = await ols.search("Duchenne muscular dystrophy", ["mondo"], rows=2)
        await ols.aclose()
        return hits

    hits = asyncio.run(go())
    assert len(hits) <= 2 and hits[0].curie == "MONDO:0010679" and hits[0].score == 1.0
    assert len({h.curie for h in hits}) == len(hits)
    if len(hits) == 2:
        assert hits[1].score == 0.5
