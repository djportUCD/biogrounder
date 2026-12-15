"""Three checks of a chosen ID, beside its existence: a term its ontology marks as not for annotation, a term of
another branch than its kind's, and a label given with the ID that is not the term's."""

from __future__ import annotations

import pytest

from biogrounder.config import Settings
from biogrounder.pipeline import Engine

from .test_core import run

TEXT = "Muscle weakness and binding were seen in cellular process studies, inherited dominantly."


@pytest.fixture(autouse=True)
def own_knowledge_folder(knowledge_dir):
    return knowledge_dir


def record(*picks, prepare=None, then=None):
    async def go():
        engine = Engine(Settings())
        try:
            if prepare:
                prepare(engine)
            res = await engine.record_client_analysis(TEXT, "s", "f", "m", "w", [], list(picks))
            return (res, await then(engine, res)) if then else res
        finally:
            await engine.aclose()

    return run(go())


def pick(mention, kind, curie, **more):
    return {"mention": mention, "kind": kind, "curie": curie, "confidence": 0.9, "match_type": "exact"} | more


def about(lines, *words):
    return [n for n in lines if all(w in n for w in words)]


# ------------------------------------------------------------------ not for annotation
def test_a_term_its_ontology_says_not_to_annotate_with_goes_to_review(fake_services):
    res = record(pick("cellular process", "biological_process", "GO:0009987"))
    [reason] = about(res.review_reasons, "not for annotation")
    assert "gocheck_do_not_annotate" in reason and "goslim_plant" not in reason and res.status == "needs_review"


def test_the_subsets_can_be_changed(fake_services, knowledge_dir):
    cfg = knowledge_dir / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\nnot_for_annotation: []\n", encoding="utf-8")
    res = record(pick("cellular process", "biological_process", "GO:0009987"))
    assert not about(res.review_reasons, "not for annotation")


# ------------------------------------------------------------------ the right kind of term
def test_a_go_term_of_another_branch_is_listed_as_what_it_is(fake_services):
    res = record(pick("binding", "biological_process", "GO:0005488"))
    [a] = res.annotations
    assert a.kind == "molecular_function" and about(res.notes, "'binding' was read as a process", "function")
    assert not about(res.review_reasons, "is not under")


def test_a_go_term_of_its_own_branch_is_left_alone(fake_services):
    res = record(pick("sarcolemma", "cellular_component", "GO:0042383"))
    assert res.annotations[0].kind == "cellular_component" and not about(res.notes, "was read as")


def test_an_hp_term_outside_phenotypic_abnormality_goes_to_review(fake_services):
    res = record(
        pick("inherited dominantly", "phenotype", "HP:0000006"), pick("Muscle weakness", "phenotype", "HP:0001324")
    )
    [reason] = about(res.review_reasons, "is not under HP:0000118")
    assert "'inherited dominantly'" in reason and not about(res.review_reasons, "Muscle weakness", "is not under")


def test_a_branch_lookup_that_fails_is_listed_and_retried(fake_services):
    def down(engine):
        engine._ancestors = engine.ols.ancestors

        async def fail(*_):
            raise RuntimeError("boom")

        engine.ols.ancestors = fail

    async def again(engine, res):
        engine.ols.ancestors = engine._ancestors
        out = await engine.retry_run(res.run_id, 0)
        return out, engine.store.get_run(res.run_id)

    res, (out, saved) = record(pick("inherited dominantly", "phenotype", "HP:0000006"), prepare=down, then=again)
    assert ("ols", "kind check", "retry") in {(f.source, f.step, f.redo) for f in res.failed_lookups}
    assert out["still_failing"] == [] and about(saved.review_reasons, "is not under HP:0000118")


# ------------------------------------------------------------------ the label given with an ID
def test_a_label_that_is_not_the_terms_goes_to_review(fake_services):
    res = record(pick("Muscle weakness", "phenotype", "HP:0001324", label="Obesity"))
    [reason] = about(res.review_reasons, "the label given")
    assert "'Obesity'" in reason and "'Muscle weakness'" in reason


@pytest.mark.parametrize("label", ["Muscle weakness", "muscular weakness", None, ""])
def test_the_terms_label_or_a_synonym_is_fine(fake_services, label):
    res = record(pick("Muscle weakness", "phenotype", "HP:0001324", label=label))
    assert not about(res.review_reasons, "the label given")


def test_a_gene_by_its_symbol_or_name(fake_services):
    for label in ("DMD", "dystrophin"):
        res = record(pick("DMD", "gene", "NCBIGene:1756", label=label))
        assert not about(res.review_reasons, "the label given"), label
    res = record(pick("DMD", "gene", "NCBIGene:1756", label="utrophin"))
    assert about(res.review_reasons, "the label given")
