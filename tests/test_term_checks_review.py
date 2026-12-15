"""Found in review of the three term checks: what they must not miss, and must not flag."""

from __future__ import annotations

import pytest

from biogrounder.config import Settings
from biogrounder.pipeline import Engine

from . import conftest as cf
from .test_core import run

TEXT = "Muscle weakness and binding were seen in cellular process studies, inherited dominantly."


@pytest.fixture(autouse=True)
def own_knowledge_folder(knowledge_dir):
    return knowledge_dir


def record(*picks, prepare=None, then=None, text=TEXT):
    async def go():
        engine = Engine(Settings())
        try:
            if prepare:
                prepare(engine)
            res = await engine.record_client_analysis(text, "s", "f", "m", "w", [], list(picks))
            return (res, await then(engine, res)) if then else res
        finally:
            await engine.aclose()

    return run(go())


def pick(mention, kind, curie, **more):
    return {"mention": mention, "kind": kind, "curie": curie, "confidence": 0.9, "match_type": "exact"} | more


def about(lines, *words):
    return [n for n in lines if all(w in n for w in words)]


def resolve_down_for(*curies):
    """First record: the ID lookup of these IDs fails (an outage). The retry asks with it working."""

    def prepare(engine):
        real = engine.sources.resolve
        engine._real_resolve = real

        async def flaky(curie):
            if curie in curies:
                raise RuntimeError("down")
            return await real(curie)

        engine.sources.resolve = flaky

    async def again(engine, res):
        engine.sources.resolve = engine._real_resolve
        out = await engine.retry_run(res.run_id, 0)
        return out, engine.store.get_run(res.run_id)

    return prepare, again


# 1. A kind-check lookup that fails is hidden: no note, no review reason.
def test_failed_kind_check_is_said_somewhere(fake_services):
    def down(engine):
        async def fail(*_):
            raise RuntimeError("boom")

        engine.ols.ancestors = fail

    res = record(pick("inherited dominantly", "phenotype", "HP:0000006"), prepare=down)
    assert ("ols", "kind check") in {(f.source, f.step) for f in res.failed_lookups}
    said = [*res.notes, *res.review_reasons]
    assert any("HP:0000006" in s and ("not checked" in s or "did not answer" in s) for s in said), (
        res.status,
        said,
    )


# 2. The ID check failed at record time; retry checks the ID "with everything a term gets" but not the label.
def test_label_is_checked_after_a_retried_id_check(fake_services):
    prepare, again = resolve_down_for("HP:0001324")
    _, (out, saved) = record(
        pick("Muscle weakness", "phenotype", "HP:0001324", label="Obesity"), prepare=prepare, then=again
    )
    assert out["still_failing"] == []
    assert about(saved.review_reasons, "the label given"), saved.review_reasons


# 3. Same, for the kind: a GO function chosen as a process stays a process after the retried ID check.
def test_kind_is_fixed_after_a_retried_id_check(fake_services):
    prepare, again = resolve_down_for("GO:0005488")
    _, (out, saved) = record(pick("binding", "biological_process", "GO:0005488"), prepare=prepare, then=again)
    assert out["still_failing"] == []
    [a] = saved.annotations
    assert a.id_check == "valid"
    assert a.kind == "molecular_function", (a.kind, saved.notes)


# 4. A label mismatch found at record time is removed by a retried ID check and never comes back.
def test_label_reason_survives_retry_of_the_replacement(fake_services):
    prepare, again = resolve_down_for("GO:0042383")  # the successor of the obsolete GO:0005636
    res, (_out, saved) = record(
        pick("sarcolemma", "cellular_component", "GO:0005636", label="nucleus"), prepare=prepare, then=again
    )
    assert about(res.review_reasons, "the label given")
    assert about(saved.review_reasons, "the label given"), saved.review_reasons


# 5. An obsolete ID given with its old (current-looking) label, replaced by its successor.
def test_obsolete_id_with_its_plain_label_is_not_a_label_mismatch(fake_services):
    res = record(pick("sarcolemma", "cellular_component", "GO:0005636", label="sarcolemma membrane"))
    assert res.annotations[0].curie == "GO:0042383"
    assert not about(res.review_reasons, "the label given"), res.review_reasons


# 6. An obsolete HP term without a replacement: 'is obsolete' is the reason; 'is not under' is noise.
def test_obsolete_hp_term_is_not_also_called_another_kind(fake_services, monkeypatch):
    monkeypatch.setitem(
        cf.TERMS,
        "HP:0000999",
        {"label": "obsolete Something", "onto": "hp", "syn": [], "desc": "", "xrefs": [], "obsolete": True},
    )
    res = record(pick("something", "phenotype", "HP:0000999"))
    assert about(res.review_reasons, "is obsolete")
    assert not about(res.review_reasons, "is not under"), res.review_reasons


# 7. A clinical-course HP term (onset), as often grounded from 'congenital': a Clinical modifier is a phenotype here.
def test_an_onset_term_is_a_phenotype(fake_services, monkeypatch):
    monkeypatch.setitem(
        cf.TERMS, "HP:0003577", {"label": "Congenital onset", "onto": "hp", "syn": [], "desc": "", "xrefs": []}
    )
    monkeypatch.setitem(cf.PARENTS, "HP:0003577", ["HP:0003674"])
    monkeypatch.setitem(cf.PARENTS, "HP:0003674", ["HP:0012823"])  # Onset, under Clinical modifier
    res = record(pick("congenital", "phenotype", "HP:0003577"), text="A congenital myopathy.")
    assert not about(res.review_reasons, "is not under"), res.review_reasons


# 8. Older config: keys absent -> defaults; null values -> off; no crash.
def test_config_without_the_keys_uses_defaults(fake_services, knowledge_dir):
    cfg = knowledge_dir / "config.yaml"
    body = cfg.read_text(encoding="utf-8")
    body = body.split("# Terms an ontology marks")[0]
    cfg.write_text(body, encoding="utf-8")
    res = record(
        pick("cellular process", "biological_process", "GO:0009987"),
        pick("binding", "biological_process", "GO:0005488"),
    )
    assert about(res.review_reasons, "not for annotation")
    assert res.annotations[1].kind == "molecular_function"


def test_kind_branches_with_a_null_kind_does_not_crash(fake_services, knowledge_dir):
    cfg = knowledge_dir / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace('pathway: {GO: "GO:0008150"}', "pathway:"), encoding="utf-8")
    res = record(pick("binding", "biological_process", "GO:0005488"))
    assert res.annotations[0].kind == "molecular_function"


# 9. Gene labels as ground_terms gives them, and forms an AI is likely to use.
@pytest.mark.parametrize("label", ["DMD (human): dystrophin", "DMD", "dystrophin", "dmd"])
def test_gene_labels(fake_services, label):
    res = record(pick("DMD", "gene", "NCBIGene:1756", label=label), text="DMD is mutated.")
    assert not about(res.review_reasons, "the label given"), res.review_reasons


# 10. Case, punctuation and plural differences.
@pytest.mark.parametrize("label", ["muscle weakness", "Muscle-weakness", "MUSCLE WEAKNESS."])
def test_label_forms(fake_services, label):
    res = record(pick("Muscle weakness", "phenotype", "HP:0001324", label=label))
    assert not about(res.review_reasons, "the label given"), res.review_reasons


# 11. GO term chosen as 'pathway' or 'other'; MP term as phenotype.
def test_go_process_as_pathway_and_other_kinds(fake_services):
    res = record(
        pick("cellular process", "pathway", "GO:0009987"),
        pick("binding", "other", "GO:0005488"),
        pick("obese", "phenotype", "MP:0001261"),
        text="cellular process, binding, obese",
    )
    kinds = [a.kind for a in res.annotations]
    assert kinds == ["pathway", "other", "phenotype"], kinds
    assert not about(res.review_reasons, "is not under")
    assert not about(res.notes, "was read as")


# 12. A GO function chosen as pathway is relabelled.
def test_go_function_as_pathway(fake_services):
    res = record(pick("binding", "pathway", "GO:0005488"))
    assert res.annotations[0].kind == "molecular_function"


# 13. How many ancestor lookups an HP phenotype costs, and none for MP / GO.
def test_ancestor_calls(fake_services):
    calls = []

    def count(engine):
        real = engine.ols.ancestors

        async def counted(c):
            calls.append(c)
            return await real(c)

        engine.ols.ancestors = counted

    record(
        pick("Muscle weakness", "phenotype", "HP:0001324"),
        pick("sarcolemma", "cellular_component", "GO:0042383"),
        pick("obese", "phenotype", "MP:0001261"),
        prepare=count,
    )
    assert calls == ["HP:0001324"], calls
