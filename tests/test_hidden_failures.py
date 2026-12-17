"""A source that does not answer must never look like a source that has nothing: what an analysis, a saved run
and a lookup say when an outside service is down."""

from __future__ import annotations

import pytest
from httpx import Response

from biogrounder.models import Correction

from .conftest import FakeAnthropic, pubtator
from .test_core import make_engine, run
from .test_trial_fixes import _mention
from .test_variant_links import DISEASE, METFORMIN, connect, engine_does

TEXT = "Duchenne muscular dystrophy was studied. Cells were treated with metformin."
READING = {
    "summary": "s",
    "function": "f",
    "mechanism": "m",
    "why": "w",
    "mentions": [_mention("Duchenne muscular dystrophy", "disease", "Duchenne muscular dystrophy")],
    "relations": [],
}
CHOICE = {
    "decisions": [
        {"mention_index": 0, "curie": "MONDO:0010679", "match_type": "exact", "confidence": 0.95, "rationale": "r"}
    ]
}
PUBTATOR = r"https://www\.ncbi\.nlm\.nih\.gov/research/pubtator3-api/"
MONARCH = r"https://api-v3\.monarchinitiative\.org/v3/api/entity/.*"
MYDISEASE = r"https://mydisease\.info/v1/query.*"
DOWN = Response(400)  # refused at once: a 5xx is retried, which only makes the test slow


@pytest.fixture(autouse=True)
def own_knowledge_folder(knowledge_dir):
    return knowledge_dir


def analyze(prepare=None, then=None):
    async def go():
        engine = make_engine(FakeAnthropic([READING, CHOICE]))
        try:
            if prepare:
                prepare(engine)
            res = await engine.analyze(TEXT)
            return (res, await then(engine, res)) if then else res
        finally:
            await engine.aclose()

    return run(go())


def about(notes, *words):
    return [n for n in notes if all(w in n for w in words)]


def test_nothing_is_said_when_every_source_answers(fake_services):
    res = analyze()
    assert res.annotations[0].curie == "MONDO:0010679"
    assert not about(res.notes, "did not answer")


@pytest.mark.usefixtures("missed_listed_only")
def test_a_failed_connection_lookup_is_not_no_connection(fake_services):
    fake_services.get(url__regex=PUBTATOR + "entity/autocomplete/.*").mock(return_value=DOWN)
    res = analyze()
    assert res.literature_connections == []
    [note] = about(res.notes, "literature connections", "did not answer")
    assert "MONDO:0010679" in note and "find_literature_connections" in note
    assert res.status == "auto"  # an extra is missing; the IDs are as good as they were


def test_connections_that_break_altogether_are_said_to_be_missing(fake_services):
    def broken(engine):
        async def fail(*_, **__):
            raise RuntimeError("boom")

        engine.literature_connections = fail

    [note] = about(analyze(broken).notes, "literature connections")
    assert "RuntimeError" in note


def test_asking_again_for_the_connections_takes_the_note_back(fake_services):
    route = fake_services.get(url__regex=PUBTATOR + "entity/autocomplete/.*")
    route.mock(return_value=DOWN)

    async def again(engine, res):
        still = await engine.connect_run(res.run_id)
        after_failure = engine.store.get_run(res.run_id)
        route.mock(side_effect=pubtator)
        now = await engine.connect_run(res.run_id)
        return still, after_failure, now, engine.store.get_run(res.run_id)

    _, (still, after_failure, now, saved) = analyze(then=again)
    assert still["warnings"] and len(about(after_failure.notes, "literature connections")) == 1
    assert "warnings" not in now and not about(saved.notes, "literature connections")


@pytest.mark.usefixtures("missed_listed_only")
def test_a_helper_that_does_not_answer_is_named_once(fake_services):
    fake_services.get(url__regex=MYDISEASE).mock(return_value=DOWN)
    res = analyze()
    [note] = about(res.notes, "mydisease", "did not answer")
    assert "Duchenne muscular dystrophy" in note and res.status == "auto"


def test_monarch_being_down_is_said_for_the_terms_it_concerns(fake_services):
    fake_services.get(url__regex=MONARCH).mock(return_value=DOWN)
    res = analyze()
    assert not any(r.get("source") == "monarch" for r in res.annotations[0].related)
    [note] = about(res.notes, "monarch did not answer")
    assert "MONDO:0010679" in note and "codes" in note


def test_treatment_files_that_cannot_be_fetched_are_said(fake_services):
    fake_services.get(url__regex=r"https://github\.com/monarch-initiative/maxo-annotations/.*").mock(return_value=DOWN)
    res = analyze()
    [note] = about(res.notes, "maxo_annotations did not answer")
    assert "MONDO:0010679" in note
    assert not about(res.notes, "dismech")  # that file did come


def test_a_failed_crosswalk_is_not_no_equivalent(fake_services):
    def broken(engine):
        async def fail(*_):
            raise RuntimeError("boom")

        engine.ols.crosswalk = fail

    [note] = about(analyze(broken).notes, "equivalent")
    assert "MONDO:0010679" in note


def test_a_term_added_by_a_correction_brings_its_notes(fake_services):
    async def correct(engine, res):
        fake_services.get(url__regex=MONARCH).mock(return_value=DOWN)
        await engine.feedback(res.run_id, [Correction(mention="weak muscles", correct_curie="HP:0001324")])
        return engine.store.get_run(res.run_id)

    _, saved = analyze(then=correct)
    assert "HP:0001324" in {a.curie for a in saved.annotations}
    [note] = about(saved.notes, "monarch did not answer")
    assert "HP:0001324" in note


def test_an_id_that_could_not_be_looked_up_is_not_a_kind_pubtator_lacks(fake_services):
    async def ask(engine):
        async def fail(_):
            raise RuntimeError("boom")

        engine.sources.resolve = fail
        return (
            await engine.literature_for_ids(["MONDO:0010679"]),
            await engine.literature_neighbours("MONDO:0010679"),
        )

    out, near = engine_does(ask)
    assert out["not_covered"] == [] and about(out["warnings"], "MONDO:0010679", "RuntimeError")
    assert "RuntimeError" in near["error"] and "no PubTator3 entity" not in near["error"]


def test_missing_example_papers_are_said(fake_services):
    full = connect(DISEASE, METFORMIN, {"curie": "rs113993960"})
    assert any(c.get("example_papers") for c in full["connections"]) and "warnings" not in full
    fake_services.get(url__regex=PUBTATOR + "search/.*").mock(return_value=DOWN)
    out = connect(DISEASE, METFORMIN, {"curie": "rs113993960"})
    assert out["connections"] and about(out["warnings"], "example papers")
