"""Found in review of the retry: what a retry must keep, and what it must not claim."""

from __future__ import annotations

import pytest

from biogrounder.models import AnalysisResult

from .conftest import FakeAnthropic
from .test_core import make_engine, run
from .test_hidden_failures import DOWN, MONARCH, TEXT, about, analyze


@pytest.fixture(autouse=True)
def own_knowledge_folder(knowledge_dir):
    """Each test in a folder of its own: confirming a run writes the dictionary."""
    # These tests are about the retry: the fake text's 'DMD', which an annotator also reads as the gene, would
    # send every run to review.
    with (knowledge_dir / "config.yaml").open("a", encoding="utf-8") as f:
        f.write("\nreview_possibly_missed: false\n")
    return knowledge_dir


def _legacy(res: AnalysisResult) -> AnalysisResult:
    """A run as 0.3.7 saved it: no failed_lookups, but its notes and incomplete say what failed."""
    data = res.model_dump(exclude={"failed_lookups", "failed_sources", "source_organism"})
    data["incomplete"] = True
    data["notes"] = [
        *data["notes"],
        "lookup failed: monarch did not answer for MONDO:0010679 (HTTPStatusError); codes and curated links may be missing",
    ]
    return AnalysisResult.model_validate(data)


# 1 ------------------------------------------------------------------ legacy runs lose what failed
def test_connect_on_a_legacy_run_keeps_its_failure_notes_and_incomplete(fake_services):
    async def then(engine, res):
        engine.store.save_run(_legacy(res))
        await engine.connect_run(res.run_id)
        return engine.store.get_run(res.run_id)

    _, saved = analyze(then=then)
    assert about(saved.notes, "monarch did not answer"), saved.notes
    assert saved.incomplete


def test_complete_on_a_legacy_run_keeps_its_failure_notes_and_incomplete(fake_services):
    async def then(engine, res):
        engine.store.save_run(_legacy(res))
        await engine.complete_run(res.run_id, 0)
        return engine.store.get_run(res.run_id)

    _, saved = analyze(then=then)
    assert about(saved.notes, "monarch did not answer"), saved.notes
    assert saved.incomplete


# 2 ------------------------------------------------------------------ obsolete ID whose replacement could not be checked
OBS_TEXT = "The sarcolemma membrane was damaged."
OBS_PICK = {
    "mention": "sarcolemma membrane",
    "kind": "cellular_component",
    "curie": "GO:0005636",
    "match_type": "exact",
    "confidence": 0.9,
    "rationale": "r",
}


def _record_obsolete_then_retry():
    async def go():
        engine = make_engine(FakeAnthropic([]))
        try:
            real = engine.sources.resolve

            async def flaky(curie, *a, **k):
                if curie == "GO:0042383":
                    raise RuntimeError("down")
                return await real(curie, *a, **k)

            engine.sources.resolve = flaky
            res = await engine.record_client_analysis(OBS_TEXT, "", "", "", "", [], [OBS_PICK])
            engine.sources.resolve = real
            out = await engine.retry_run(res.run_id, 0)
            return res, out, engine.store.get_run(res.run_id)
        finally:
            await engine.aclose()

    return run(go())


def test_obsolete_replacement_checked_again_keeps_models_confidence_and_drops_stale_reasons(fake_services):
    res, _out, saved = _record_obsolete_then_retry()
    assert ("id check", "GO:0005636") in {(f.step, f.about) for f in res.failed_lookups}
    [a] = saved.annotations
    assert a.curie == "GO:0042383" and a.id_check == "replaced"
    # A fresh analysis with the service up would keep the model's 0.9 and say only 'replaced by'.
    assert a.confidence == 0.9
    assert not [r for r in saved.review_reasons if "GO:0005636 is obsolete (see" in r]
    assert not [r for r in saved.review_reasons if "GO:0005636 has low confidence" in r]


# 3 ------------------------------------------------------------------ an ID check redone keeps what the run said of the term
DMD_TEXT = "Duchenne muscular dystrophy (DMD) was studied."


def test_an_id_check_redone_keeps_the_listed_phrases_choices(fake_services):
    picks = [
        {
            "mention": "Duchenne muscular dystrophy",
            "kind": "disease",
            "curie": "MONDO:0010679",
            "match_type": "exact",
            "confidence": 0.95,
            "rationale": "r1",
        },
        {
            "mention": "DMD",
            "kind": "disease",
            "curie": "MONDO:0010679",
            "match_type": "exact",
            "confidence": 0.7,
            "rationale": "r2",
        },
    ]

    async def go():
        engine = make_engine(FakeAnthropic([]))
        try:
            real = engine.sources.resolve

            async def down(*_, **__):
                raise RuntimeError("down")

            engine.sources.resolve = down
            res = await engine.record_client_analysis(DMD_TEXT, "", "", "", "", [], picks)
            engine.sources.resolve = real
            out = await engine.retry_run(res.run_id, 0)
            return res, out, engine.store.get_run(res.run_id)
        finally:
            await engine.aclose()

    res, _out, saved = run(go())
    [before] = res.annotations
    assert before.id_check == "unverified" and before.other_mention_choices
    [after] = saved.annotations
    assert after.id_check == "valid"
    assert after.other_mentions == before.other_mentions
    assert after.other_mention_choices == before.other_mention_choices


# 4 ------------------------------------------------------------------ the scan is reported answered when nothing asked it
def test_a_scan_failure_is_not_said_answered_when_no_annotator_is_active(monkeypatch, fake_services):
    monkeypatch.setenv("BIOPORTAL_API_KEY", "k")
    from httpx import Response

    fake_services.post(url__regex=r"https://data\.bioontology\.org/annotator.*").mock(return_value=Response(400))

    async def then(engine, res):
        engine.sources.annotators_active = lambda: False  # e.g. the key was removed, or the source turned off
        out = await engine.retry_run(res.run_id, 0)
        return out, engine.store.get_run(res.run_id)

    res, (out, _saved) = analyze(then=then)
    assert ("bioportal", "text annotator") in {(f.source, f.step) for f in res.failed_lookups}
    assert not [f for f in out["answered"] if f["step"] == "text annotator"], out["answered"]


# 5 ------------------------------------------------------------------ equivalents asked again, but not what depended on them
DOID_PICK = {
    "mention": "Duchenne muscular dystrophy",
    "kind": "disease",
    "curie": "DOID:11723",
    "match_type": "exact",
    "confidence": 0.95,
    "rationale": "r",
}


def test_equivalent_ids_asked_again_also_bring_the_monarch_links_they_unlock(fake_services):
    async def go():
        engine = make_engine(FakeAnthropic([]))
        try:
            whole = await engine.record_client_analysis(DMD_TEXT, "", "", "", "", [], [DOID_PICK])
            real = engine.ols.crosswalk

            async def down(*_, **__):
                raise RuntimeError("down")

            engine.ols.crosswalk = down
            res = await engine.record_client_analysis(DMD_TEXT, "", "", "", "", [], [DOID_PICK])
            engine.ols.crosswalk = real
            out = await engine.retry_run(res.run_id, 0)
            return whole, res, out, engine.store.get_run(res.run_id)
        finally:
            await engine.aclose()

    whole, res, out, saved = run(go())
    [w] = whole.annotations
    assert {(f.step, f.about) for f in res.failed_lookups} == {("equivalent IDs", "DOID:11723")}
    [a] = saved.annotations
    assert out["still_failing"] == [] and saved.failed_lookups == []
    assert a.codes.get("MONDO") == w.codes.get("MONDO")
    assert sorted(a.sources) == sorted(w.sources)
    assert len(a.related) == len(w.related)


# 6 ------------------------------------------------------------------ a person's save during a retry
def test_a_review_saved_while_a_retry_runs_is_kept(fake_services):
    route = fake_services.get(url__regex=MONARCH)
    route.mock(return_value=DOWN)

    async def then(engine, res):
        from .conftest import monarch_entity

        def meanwhile(request):
            r = engine.store.get_run(res.run_id)
            if r.status != "reviewed":  # a curator approves the run while the retry waits for Monarch
                r.status, r.review_reasons = "reviewed", []
                engine.store.save_run(r)
            return monarch_entity(request)

        route.mock(side_effect=meanwhile)
        out = await engine.retry_run(res.run_id, 0)
        return out, engine.store.get_run(res.run_id)

    res, (out, saved) = analyze(then=then)
    assert res.status == "auto"
    assert saved.status == "reviewed", (out["status_was"], saved.status)


# 7 ------------------------------------------------------------------ a person-confirmed ID changed by a retry
def test_a_retry_does_not_replace_an_id_a_person_confirmed(fake_services):
    async def go():
        engine = make_engine(FakeAnthropic([]))
        try:
            real = engine.sources.resolve

            async def down(*_, **__):
                raise RuntimeError("down")

            engine.sources.resolve = down
            res = await engine.record_client_analysis(OBS_TEXT, "", "", "", "", [], [OBS_PICK])
            engine.sources.resolve = real
            engine.confirm_run(res.run_id, "checked by hand")
            reviewed = engine.store.get_run(res.run_id)
            out = await engine.retry_run(res.run_id, 0)
            return reviewed, out, engine.store.get_run(res.run_id)
        finally:
            await engine.aclose()

    reviewed, _out, saved = run(go())
    assert reviewed.status == "reviewed" and reviewed.annotations[0].curie == "GO:0005636"
    assert saved.annotations[0].curie == "GO:0005636"
    assert saved.review_reasons == []


# 8 ------------------------------------------------------------------ MCP schemas with failures present
def test_mcp_answers_with_failed_lookups_pass_their_schemas(fake_services):
    import asyncio

    from biogrounder.config import Settings
    from biogrounder.mcp_server import ChosenAnnotation, build_server

    from .test_outputs import _checker

    fake_services.get(url__regex=MONARCH).mock(return_value=DOWN)
    server = build_server(Settings())
    call = _checker(server, set())

    async def go():
        got = await call(
            "record_analysis",
            text=TEXT,
            summary="s",
            function="f",
            mechanism="m",
            why="w",
            annotations=[
                ChosenAnnotation(
                    mention="Duchenne muscular dystrophy", kind="disease", curie="MONDO:0010679", confidence=0.9
                )
            ],
        )
        assert got["failed_lookups"] and got["failed_sources"] == ["monarch"]
        await call("get_run", run_id=got["run_id"])
        out = await call("retry_failed_lookups", run_id=got["run_id"], wait_seconds=0)
        assert out["still_failing"]

    asyncio.run(go())


# 9 ------------------------------------------------------------------ one outage, one entry per mention?
def test_one_search_outage_is_one_entry_per_mention(fake_services):
    fake_services.get(url__regex=r"https://www\.ebi\.ac\.uk/ols4/api/search.*").mock(return_value=DOWN)
    res = analyze()
    searches = [(f.source, f.step, f.about, f.error) for f in res.failed_lookups if f.step == "search"]
    assert len({(s, st, a) for s, st, a, _ in searches}) == len(searches)
