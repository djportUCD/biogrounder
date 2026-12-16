"""Found in review of multi-span quotes, possibly missed terms and other counterparts."""

from __future__ import annotations

import pytest

from biogrounder.config import Settings
from biogrounder.models import AnalysisResult, Annotation, Correction
from biogrounder.pipeline import MISSED_NOTE, Engine, _take_in_scan
from biogrounder.validation import across_a_list, text_support

from .test_core import run
from .test_source_organism import READING, analyze


@pytest.fixture(autouse=True)
def own_knowledge_folder(knowledge_dir):
    return knowledge_dir


# 1. validation._GAP is redefined as a regex; across_a_list still uses _GAP as the integer 6.
def test_across_a_list_still_works():
    assert across_a_list("Th17 differentiation and response", "Th17 response")


def test_text_support_mention_said_across_a_list():
    assert text_support("Th17 differentiation and response", None, [], "", False, "Th17 response") == "mention"


# 2. A quote that is only an ellipsis (or only punctuation) has no spans, so nothing is "missing".
def test_a_quote_of_only_an_ellipsis_is_not_in_the_text(fake_services):
    res = analyze({**READING, "source_organisms": [{"organism": "bovine", "quote": "…"}]})
    [src] = res.source_organisms
    assert not src.quote_in_text


# 3. Codes are keyed by system *name* (config code_systems), not prefix: 'Disease Ontology', not 'DOID'.
def test_a_code_under_its_system_name_is_not_missed():
    res = AnalysisResult(
        run_id="r",
        created="c",
        text="t",
        summary="",
        function="",
        mechanism="",
        why="",
        annotations=[
            Annotation(
                mention="DMD",
                kind="disease",
                curie="MONDO:0010679",
                codes={"Disease Ontology": ["11723"], "Human Phenotype Ontology": ["0003560"]},
            )
        ],
    )
    systems = {"Disease Ontology": ["DOID"], "Human Phenotype Ontology": ["HP"]}  # as config.yaml code_systems
    _take_in_scan(res, [{"curie": "DOID:11723", "label": "DMD", "source": "bioportal"}], systems=systems)
    assert res.possibly_missed == []


# 4. retry with nothing to retry returns early: a saved auto run with possibly_missed stays auto.
def test_retry_settles_a_saved_auto_run_with_possibly_missed(fake_services):
    async def go():
        engine = Engine(Settings())
        try:
            res = AnalysisResult(
                run_id=engine.store.new_run_id(),
                created="c",
                text="DMD boys.",
                summary="",
                function="",
                mechanism="",
                why="",
                failed_lookups=[],
                status="auto",
                annotations=[Annotation(mention="DMD", kind="disease", curie="MONDO:0010679")],
                outside_annotations=[{"curie": "HP:0001324", "label": "Muscle weakness", "source": "pubtator"}],
                possibly_missed=[{"curie": "HP:0001324", "label": "Muscle weakness", "source": "pubtator"}],
            )
            engine.store.save_run(res)
            await engine.retry_run(res.run_id, wait_seconds=0)
            return engine.store.get_run(res.run_id)
        finally:
            await engine.aclose()

    got = run(go())
    assert got.status == "needs_review" and any(r.startswith(MISSED_NOTE) for r in got.review_reasons)


# 5. A correction that moves a counterpart gene to another searched species keeps the old other_counterparts:
#    the chosen gene is listed as its own other counterpart.
RAT_TEXT = "Bsep was measured in rat hepatocytes."
HUMAN_BSEP = {"mention": "Bsep", "kind": "gene", "curie": "NCBIGene:8647", "match_type": "exact", "confidence": 0.95}
RAT_CELLS = {"mention": "rat hepatocytes", "kind": "cell_type", "curie": None, "rationale": "none fits"}


def test_a_correction_clears_stale_other_counterparts(fake_services):
    async def go():
        engine = Engine(Settings())
        try:
            res = await engine.record_client_analysis(RAT_TEXT, "s", "f", "m", "w", [], [HUMAN_BSEP, RAT_CELLS])
            await engine.feedback(res.run_id, [Correction(mention="Bsep", correct_curie="NCBIGene:27413")])
            return engine.store.get_run(res.run_id)
        finally:
            await engine.aclose()

    got = run(go())
    [gene] = [a for a in got.annotations if a.kind == "gene"]
    assert gene.curie == "NCBIGene:27413"
    assert "NCBIGene:27413" not in [c.gene for c in gene.other_counterparts], gene.other_counterparts
    assert not any("Mus musculus Abcb11 (NCBIGene:27413) (other_counterparts)" in n for n in got.notes), got.notes


# 6. A wrong_curie correction leaves other_counterparts on an annotation that now has no ID.
def test_a_rejection_clears_other_counterparts(fake_services):
    async def go():
        engine = Engine(Settings())
        try:
            res = await engine.record_client_analysis(RAT_TEXT, "s", "f", "m", "w", [], [HUMAN_BSEP, RAT_CELLS])
            await engine.feedback(res.run_id, [Correction(mention="Bsep", wrong_curie="NCBIGene:8647")])
            return engine.store.get_run(res.run_id)
        finally:
            await engine.aclose()

    got = run(go())
    [gene] = [a for a in got.annotations if a.kind == "gene"]
    assert gene.curie is None and gene.other_counterparts == []
