"""A quote made of several spans; terms the annotators found and the run has not; the text's gene in every
species genes are searched in."""

from __future__ import annotations

import pytest

from biogrounder.config import Settings
from biogrounder.models import AnalysisResult, Annotation
from biogrounder.pipeline import MISSED_NOTE, Engine, _take_in_scan
from biogrounder.validation import spans_not_in, spans_of, text_support

from .conftest import monarch_entity
from .test_core import run
from .test_hidden_failures import DOWN, MONARCH
from .test_retry_review import analyze as analyze_dmd
from .test_source_organism import BOVINE, READING, analyze


@pytest.fixture(autouse=True)
def own_knowledge_folder(knowledge_dir):
    return knowledge_dir


# ------------------------------------------------------------------ a quote of several spans
def test_a_quote_is_split_where_words_were_left_out():
    assert spans_of("cells were … isolated from ... bovine ovaries [...] in medium") == [
        "cells were",
        "isolated from",
        "bovine ovaries",
        "in medium",
    ]
    text = "Granulosa cells were isolated, after washing, from bovine ovaries."
    assert spans_not_in(text, "Granulosa cells … from bovine ovaries") == []
    assert spans_not_in(text, "cells were isolated , after washing") == []  # commas respaced
    assert spans_not_in(text, "Granulosa cells … from porcine ovaries") == ["from porcine ovaries"]


def test_a_source_quoted_in_several_spans_is_in_the_text(fake_services):
    quote = "Granulosa cells … isolated from … bovine ovaries"
    res = analyze({**READING, "source_organisms": [{"organism": "bovine", "quote": quote}]})
    [src] = res.source_organisms
    assert BOVINE.startswith("Granulosa cells") and src.quote_in_text and src.spans_not_in_text == []
    assert not any("not in the text" in n for n in res.notes)


def test_the_spans_that_are_not_there_are_named(fake_services):
    res = analyze({**READING, "source_organisms": [{"organism": "bovine", "quote": "Granulosa cells … from cows"}]})
    [src] = res.source_organisms
    assert not src.quote_in_text and src.spans_not_in_text == ["from cows"]
    [note] = [n for n in res.notes if "not in the text" in n]
    assert "1 of its 2 spans" in note and "'from cows'" in note


def test_evidence_quoted_in_several_spans_supports_the_term():
    text = "Mice lacking leptin became obese and later, after weeks, diabetic."
    assert text_support(text, "nothing", [], "mice lacking leptin … became obese", False) == "quote"
    assert text_support(text, "nothing", [], "mice lacking leptin … became thin", False) == "none"


# ------------------------------------------------------------------ possibly missed
def chosen(curie="MONDO:0010679", **more):
    return Annotation(mention="DMD", kind="disease", curie=curie, **more)


def run_with(*annotations):
    return AnalysisResult(
        run_id="r", created="c", text="t", summary="", function="", mechanism="", why="", annotations=list(annotations)
    )


def test_a_term_the_annotators_found_and_the_run_has_not_goes_to_review():
    res = run_with(chosen(codes={"MeSH": ["D020388"]}, xrefs=["DOID:11723"]))
    hints = [
        {"curie": "MESH:D020388", "label": "DMD", "source": "pubtator"},  # the run's own term, by its code
        {"curie": "DOID:11723", "label": "DMD", "source": "bioportal"},  # ... by an equivalent
        {"curie": "HP:0001324", "label": "Muscle weakness", "source": "pubtator"},
    ]
    _take_in_scan(res, hints)
    assert [h["curie"] for h in res.possibly_missed] == ["HP:0001324"]
    [reason] = [r for r in res.review_reasons if r.startswith(MISSED_NOTE)]
    assert "Muscle weakness" in reason
    _take_in_scan(res, hints[:2])  # asked again, nothing is missed: the reason goes
    assert not [r for r in res.review_reasons if r.startswith(MISSED_NOTE)]


def test_it_can_be_only_listed():
    res = run_with(chosen())
    _take_in_scan(res, [{"curie": "HP:0001324", "label": "Muscle weakness", "source": "pubtator"}], review=False)
    assert res.possibly_missed and not res.review_reasons


def test_a_run_without_ids_says_it_once():
    res = run_with(Annotation(mention="x", kind="disease"))
    _take_in_scan(res, [{"curie": "HP:0001324", "label": "Muscle weakness", "source": "pubtator"}])
    assert res.possibly_missed and not [r for r in res.review_reasons if r.startswith(MISSED_NOTE)]


# ------------------------------------------------------------------ the text's gene in every searched species
RAT_TEXT = "Bsep was measured in rat hepatocytes."
HUMAN_BSEP = {"mention": "Bsep", "kind": "gene", "curie": "NCBIGene:8647", "match_type": "exact", "confidence": 0.95}
RAT_CELLS = {"mention": "rat hepatocytes", "kind": "cell_type", "curie": None, "rationale": "none fits"}


def test_the_other_searched_species_counterpart_is_named(fake_services):
    async def go():
        engine = Engine(Settings())
        try:
            return await engine.record_client_analysis(RAT_TEXT, "s", "f", "m", "w", [], [HUMAN_BSEP, RAT_CELLS])
        finally:
            await engine.aclose()

    res = run(go())
    [gene] = [a for a in res.annotations if a.kind == "gene"]
    assert [c.gene for c in gene.counterpart_of] == ["NCBIGene:83569"]
    assert [(c.gene, c.symbol, c.species) for c in gene.other_counterparts] == [
        ("NCBIGene:27413", "Abcb11", "Mus musculus")
    ]
    [note] = [n for n in res.notes if "counterpart of the text's own gene" in n]
    assert "Mus musculus Abcb11 (NCBIGene:27413)" in note
    assert res.references()["genes"][0]["other_counterparts"][0]["gene"] == "NCBIGene:27413"


@pytest.mark.parametrize("monarch_down", [False, True])  # nothing to redo, or a lookup to redo first
def test_a_retry_sends_a_saved_run_with_possibly_missed_terms_to_review(fake_services, monarch_down):
    route = fake_services.get(url__regex=MONARCH)
    if monarch_down:
        route.mock(return_value=DOWN)

    async def then(engine, res):
        route.mock(side_effect=monarch_entity)
        r = engine.store.get_run(res.run_id)  # as a run saved before this check was
        r.status, r.review_reasons = "auto", [x for x in r.review_reasons if not x.startswith(MISSED_NOTE)]
        engine.store.save_run(r)
        await engine.retry_run(res.run_id, 0)
        return engine.store.get_run(res.run_id)

    res, saved = analyze_dmd(then=then)
    assert "NCBIGene:1756" in [h["curie"] for h in res.possibly_missed]  # 'DMD' read as the gene
    assert saved.status == "needs_review"
    assert [r for r in saved.review_reasons if r.startswith(MISSED_NOTE)]


def test_a_reviewed_run_is_not_reopened_by_a_retry(fake_services):
    async def then(engine, res):
        r = engine.store.get_run(res.run_id)
        r.status, r.review_reasons = "reviewed", []
        engine.store.save_run(r)
        await engine.retry_run(res.run_id, 0)
        return engine.store.get_run(res.run_id)

    _, saved = analyze_dmd(then=then)
    assert saved.status == "reviewed" and not saved.review_reasons


def test_an_id_written_in_the_text_is_not_missed():
    res = run_with(chosen())
    res.identifiers_in_text = [{"found": "rs123", "id": "dbSNP:rs123"}]
    _take_in_scan(res, [{"curie": "dbSNP:rs123", "label": "", "source": "pubtator"}])
    assert res.possibly_missed == [] and not res.review_reasons


def test_retry_all_takes_in_auto_runs_with_possibly_missed_terms(fake_services):
    async def then(engine, res):
        r = engine.store.get_run(res.run_id)
        r.status, r.review_reasons = "auto", [x for x in r.review_reasons if not x.startswith(MISSED_NOTE)]
        engine.store.save_run(r)
        return engine.store.runs_to_retry()

    res, listed = analyze_dmd(then=then)
    assert listed == [res.run_id]
