"""Where a method's own cells or tissue come from: an organism the text names is not therefore their source."""

from __future__ import annotations

import json

import pytest

from biogrounder.config import Settings
from biogrounder.pipeline import Engine

from .conftest import FakeAnthropic
from .test_core import make_engine, run
from .test_run_record import chat, exit_code
from .test_trial_fixes import _cellosaurus, _mention

BOVINE = "Granulosa cells were isolated from bovine ovaries. The assay replaces the mouse test."
READING = {
    "summary": "s",
    "function": "f",
    "mechanism": "m",
    "why": "w",
    "mentions": [_mention("bovine", "organism", "bovine")],
    "relations": [],
    "source_organisms": [{"organism": "bovine", "quote": "isolated from bovine ovaries"}],
}
NONE_CHOSEN = {"decisions": []}


@pytest.fixture(autouse=True)
def own_folder(knowledge_dir):
    return knowledge_dir


def analyze(reading, text=BOVINE, choice=NONE_CHOSEN):
    async def go():
        engine = make_engine(FakeAnthropic([reading, choice]))
        try:
            return await engine.analyze(text)
        finally:
            await engine.aclose()

    return run(go())


def test_a_stated_source_has_its_words_and_its_id(fake_services):
    res = analyze(READING)
    [src] = res.source_organisms
    assert (src.organism, src.quote, src.basis) == ("bovine", "isolated from bovine ovaries", "stated")
    assert src.curie == "NCBITaxon:9913" and src.quote_in_text and res.source_organism == "stated"
    assert res.references()["source organism"][0]["curie"] == "NCBITaxon:9913"


def test_the_reading_is_told_what_is_not_a_source(fake_services):
    fake = FakeAnthropic([READING, NONE_CHOSEN])

    async def go():
        engine = make_engine(fake)
        await engine.analyze(BOVINE)
        await engine.aclose()

    run(go())
    asked = json.dumps(fake.requests[0])
    assert "source_organisms" in asked and "replaces the mouse" in asked.lower() and "anti-mouse" in asked


def test_a_text_that_does_not_say_is_not_stated(fake_services):
    res = analyze({**READING, "source_organisms": []}, text="The assay replaces the mouse test.")
    assert res.source_organisms == [] and res.source_organism == "not stated"
    assert res.references()["source organism"] == [{"organism": "not stated"}]


def test_words_that_are_not_in_the_text_are_marked(fake_services):
    res = analyze({**READING, "source_organisms": [{"organism": "bovine", "quote": "from cow ovaries"}]})
    [src] = res.source_organisms
    assert src.quote_in_text is False and any("are not in the text" in n for n in res.notes)
    assert res.references()["source organism"][0]["quote_in_text"] is False


def test_the_id_of_the_same_words_among_the_terms_is_used(fake_services):
    choice = {
        "decisions": [
            {"mention_index": 0, "curie": "NCBITaxon:9913", "match_type": "exact", "confidence": 0.9, "rationale": "r"}
        ]
    }
    res = analyze(READING, choice=choice)
    assert res.source_organisms[0].curie == "NCBITaxon:9913"


def test_an_organism_no_search_names_has_no_id(fake_services):
    res = analyze({**READING, "source_organisms": [{"organism": "axolotl", "quote": "bovine ovaries"}]})
    assert res.source_organisms[0].curie is None


def test_the_calling_ai_says_it_or_it_is_not_judged(fake_services):
    async def record(**more):
        engine = Engine(Settings())
        try:
            return await engine.record_client_analysis(
                text=BOVINE, summary="s", function="f", mechanism="m", why="w", relations=[], annotations=[], **more
            )
        finally:
            await engine.aclose()

    assert run(record()).source_organism == "not judged"
    told = run(record(source_organisms=[{"organism": "bovine", "quote": "from bovine ovaries"}]))
    assert told.source_organism == "stated" and told.source_organisms[0].curie == "NCBITaxon:9913"
    assert run(record(source_organisms=[])).source_organism == "not stated"


def test_it_is_in_the_printed_answer(monkeypatch, capsys, fake_services):
    code, out = exit_code(monkeypatch, capsys, "refer", BOVINE, brain=chat([READING, NONE_CHOSEN]))
    answer = json.loads(out.out)
    assert code == 0 and answer["source_organism"] == "stated"
    assert answer["answer"]["source organism"][0]["quote"] == "isolated from bovine ovaries"


# ------------------------------------------------------------------ found in review
def test_a_cell_line_the_method_replaces_is_not_a_source(fake_services):
    _cellosaurus(fake_services)
    text = "Granulosa cells isolated from bovine ovaries replace the A549 cell assay."
    reading = {**READING, "mentions": [_mention("A549 cell", "cell_line", "A549")]}
    choice = {
        "decisions": [
            {
                "mention_index": 0,
                "curie": "Cellosaurus:CVCL_0023",
                "match_type": "exact",
                "confidence": 0.95,
                "rationale": "r",
            }
        ]
    }
    res = analyze(reading, text, choice)
    assert [s.curie for s in res.source_organisms] == ["NCBITaxon:9913"]


def test_a_cell_line_the_reading_lists_gets_its_species_from_its_record(fake_services):
    _cellosaurus(fake_services)
    text = "A549 cells were exposed to smoke."
    reading = {
        **READING,
        "mentions": [_mention("A549 cells", "cell_line", "A549")],
        "source_organisms": [{"organism": "", "quote": "A549 cells"}],
    }
    choice = {
        "decisions": [
            {
                "mention_index": 0,
                "curie": "Cellosaurus:CVCL_0023",
                "match_type": "exact",
                "confidence": 0.95,
                "rationale": "r",
            }
        ]
    }
    [src] = analyze(reading, text, choice).source_organisms
    assert (src.basis, src.curie, src.quote) == ("cell line", "NCBITaxon:9606", "A549 cells")


@pytest.mark.parametrize(
    ("word", "quote", "taxon"),
    [
        ("murine", "Murine fibroblasts", "NCBITaxon:10090"),
        ("mice", "isolated from mice", "NCBITaxon:10090"),
        ("porcine", "porcine skin", "NCBITaxon:9823"),
        ("Homo sapiens", "Homo sapiens donors", "NCBITaxon:9606"),
    ],
)
def test_common_words_for_a_species_get_that_species(fake_services, word, quote, taxon):
    text = f"{quote} were exposed to the chemical."
    res = analyze({**READING, "mentions": [], "source_organisms": [{"organism": word, "quote": quote}]}, text)
    assert [s.curie for s in res.source_organisms] == [taxon]


def test_two_words_for_one_species_are_one_source(fake_services):
    text = "Cells from mice and murine fibroblasts were used."
    said = [{"organism": "mice", "quote": "Cells from mice"}, {"organism": "murine", "quote": "murine fibroblasts"}]
    res = analyze({**READING, "mentions": [], "source_organisms": said}, text)
    assert [(s.organism, s.curie) for s in res.source_organisms] == [("mice", "NCBITaxon:10090")]


def test_a_search_that_fails_is_said(fake_services):
    from httpx import Response

    fake_services.get(url__regex=r"https://eutils\.ncbi\.nlm\.nih\.gov/entrez/eutils/.*").mock(
        return_value=Response(503)
    )
    reading = {**READING, "mentions": [], "source_organisms": [{"organism": "axolotl", "quote": "bovine ovaries"}]}
    res = analyze(reading)
    assert res.source_organisms[0].curie is None
    assert any(n.startswith("lookup failed:") and "axolotl" in n for n in res.notes)


def test_a_reading_that_leaves_it_out_has_not_judged(fake_services):
    reading = {k: v for k, v in READING.items() if k != "source_organisms"}
    assert analyze(reading).source_organism == "not judged"


def test_words_that_do_not_name_the_organism_are_said(fake_services):
    res = analyze({**READING, "source_organisms": [{"organism": "mouse", "quote": "isolated from bovine ovaries"}]})
    assert any("do not name" in n for n in res.notes)


def test_a_correction_of_a_cell_line_changes_the_species_taken_from_it(fake_services):
    _cellosaurus(fake_services)
    from biogrounder.models import Correction

    text = "A549 cells were exposed to smoke."

    async def go():
        engine = Engine(Settings())
        try:
            res = await engine.record_client_analysis(
                text=text,
                summary="s",
                function="f",
                mechanism="m",
                why="w",
                relations=[],
                annotations=[
                    {"mention": "A549 cells", "kind": "cell_line", "curie": "Cellosaurus:CVCL_0023", "confidence": 0.95}
                ],
                source_organisms=[{"organism": "", "quote": "A549 cells"}],
            )
            await engine.feedback(res.run_id, [Correction(mention="A549 cells", wrong_curie="Cellosaurus:CVCL_0023")])
            return res, engine.store.get_run(res.run_id)
        finally:
            await engine.aclose()

    before, after = run(go())
    assert before.source_organism == "from a cell line" and after.source_organism == "not stated"
    assert any("A549 cells" in n and "source" in n for n in after.notes)


# ------------------------------------------------------------------ the genes of the text's own species
PIG_TEXT = "Bsep was measured in pig hepatocytes. The method replaces the rat liver test."
MOUSE_BSEP = {"mention": "Bsep", "kind": "gene", "curie": "NCBIGene:27413", "match_type": "exact", "confidence": 0.95}
PIG_PICKS = [
    MOUSE_BSEP,
    {"mention": "pig hepatocytes", "kind": "cell_type", "curie": None, "rationale": "none fits"},
    {"mention": "rat", "kind": "organism", "curie": None, "rationale": "none fits"},
]


def record(text, picks, sources):
    async def go():
        engine = Engine(Settings())
        try:
            return await engine.record_client_analysis(text, "s", "f", "m", "w", [], picks, source_organisms=sources)
        finally:
            await engine.aclose()

    return run(go())


def test_a_gene_is_the_counterpart_of_the_source_species_only(fake_services):
    unsaid = record(PIG_TEXT, PIG_PICKS, None)  # without the source, both animals count, as before
    assert {p.species for p in unsaid.annotations[0].counterpart_of} == {"Sus scrofa", "Rattus norvegicus"}
    res = record(PIG_TEXT, PIG_PICKS, [{"organism": "pig", "quote": "pig hepatocytes"}])
    assert [p.species for p in res.annotations[0].counterpart_of] == ["Sus scrofa"]


def test_a_replaced_animal_marks_no_counterparts_among_the_candidates(fake_services):
    reading = {
        **READING,
        "mentions": [_mention("Bsep", "gene", "Bsep"), _mention("rat", "organism", "rat")],
        "source_organisms": [{"organism": "pig", "quote": "pig hepatocytes"}],
    }
    fake = FakeAnthropic([reading, {"decisions": []}])

    async def go():
        engine = make_engine(fake)
        await engine.analyze(PIG_TEXT)
        await engine.aclose()

    run(go())
    asked = json.dumps(fake.requests[1])
    assert "Sus scrofa ABCB11" in asked and "Rattus norvegicus" not in asked
