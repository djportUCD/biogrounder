"""What did not answer, as a list on the run, and asking those sources again without the model."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from httpx import Response

from biogrounder.models import AnalysisResult

from .conftest import monarch, pubtator
from .test_hidden_failures import DOWN, MONARCH, PUBTATOR, about, analyze
from .test_run_record import exit_code


@pytest.fixture(autouse=True)
def own_knowledge_folder(knowledge_dir):
    # These tests are about the retry: the fake text's 'DMD', which an annotator also reads as the gene, would
    # send every run to review.
    with (knowledge_dir / "config.yaml").open("a", encoding="utf-8") as f:
        f.write("\nreview_possibly_missed: false\n")
    return knowledge_dir


def retried(engine_run, prepare=None):
    """Analyze (Monarch, or whatever `prepare` breaks, down), then retry with the run as saved."""

    async def again(engine, res):
        if prepare:
            prepare(engine)
        out = await engine.retry_run(res.run_id, wait_seconds=0)
        return out, engine.store.get_run(res.run_id)

    return engine_run(again)


# ------------------------------------------------------------------ the list
def test_a_source_that_did_not_answer_is_listed(fake_services):
    fake_services.get(url__regex=MONARCH).mock(return_value=DOWN)
    res = analyze()
    [f] = res.failed_lookups
    assert (f.source, f.step, f.about, f.redo) == ("monarch", "codes and links", "MONDO:0010679", "retry")
    assert res.failed_sources == ["monarch"] and about(res.notes, "monarch did not answer")
    assert json.loads(res.model_dump_json())["failed_sources"] == ["monarch"]


def test_nothing_is_listed_when_every_source_answers(fake_services):
    res = analyze()
    assert res.failed_lookups == [] and res.failed_sources == [] and not res.incomplete


def test_a_search_the_model_chose_from_is_for_a_new_analysis(fake_services):
    def broken(engine):
        async def fail(*_, **__):
            raise RuntimeError("boom")

        engine.ols.search = fail

    res = analyze(broken)
    searches = [f for f in res.failed_lookups if f.step == "search"]
    assert searches and {f.source for f in searches} == {"ols"} and {f.redo for f in searches} == {"analyze again"}
    assert res.incomplete and "ols" in res.failed_sources


def test_literature_connections_that_did_not_answer_are_listed(fake_services):
    fake_services.get(url__regex=PUBTATOR + "entity/autocomplete/.*").mock(return_value=DOWN)
    res = analyze()
    listed = {(f.source, f.step, f.redo) for f in res.failed_lookups}
    # PubTator3's search for the phrase did not answer either: the model chose without it.
    assert listed == {("pubtator", "literature connections", "retry"), ("pubtator", "helper search", "analyze again")}


# ------------------------------------------------------------------ asking again
def test_a_retry_fills_in_what_was_missing_without_the_model(fake_services):
    route = fake_services.get(url__regex=MONARCH)
    route.mock(return_value=DOWN)
    # The fake model has no answers left after the analysis: asking it again would fail.
    _, (out, saved) = retried(lambda then: analyze(then=then), lambda e: route.mock(side_effect=monarch))
    assert out["retried"] == 1 and len(out["answered"]) == 1 and out["still_failing"] == []
    assert saved.failed_lookups == [] and not about(saved.notes, "monarch did not answer")
    assert "monarch" in saved.annotations[0].sources and saved.status == "auto"


def test_a_source_still_down_is_still_listed(fake_services):
    fake_services.get(url__regex=MONARCH).mock(return_value=DOWN)
    _, (out, saved) = retried(lambda then: analyze(then=then))
    assert [f["source"] for f in out["still_failing"]] == ["monarch"] and out["answered"] == []
    assert saved.failed_sources == ["monarch"] and len(about(saved.notes, "monarch did not answer")) == 1


def test_an_id_that_could_not_be_checked_is_checked_again(fake_services):
    def down(engine):
        engine._resolve = engine.sources.resolve

        async def fail(*_, **__):
            raise RuntimeError("boom")

        engine.sources.resolve = fail

    def up(engine):
        engine.sources.resolve = engine._resolve

    res, (out, saved) = retried(lambda then: analyze(down, then), up)
    [a] = res.annotations
    assert a.id_check == "unverified" and res.incomplete and res.status == "needs_review"
    assert ("ols", "id check", "MONDO:0010679") in {(f.source, f.step, f.about) for f in res.failed_lookups}
    [b] = saved.annotations
    assert b.id_check == "valid" and b.label and b.curie == "MONDO:0010679" and not saved.incomplete
    assert not any("could not be verified" in r for r in saved.review_reasons) and saved.status == "auto"
    assert out["still_failing"] == [] and saved.failed_lookups == []


def test_connections_are_asked_again(fake_services):
    route = fake_services.get(url__regex=PUBTATOR + "entity/autocomplete/.*")
    route.mock(return_value=DOWN)
    res, (out, saved) = retried(lambda then: analyze(then=then), lambda e: route.mock(side_effect=pubtator))
    assert about(res.notes, "literature connections") and out["still_failing"] == []
    assert [f.step for f in saved.failed_lookups] == ["helper search"]
    assert not about(saved.notes, "literature connections")


def test_a_search_failure_is_not_asked_again(fake_services):
    def broken(engine):
        async def fail(*_, **__):
            raise RuntimeError("boom")

        engine.ols.search = fail

    _, (out, saved) = retried(lambda then: analyze(broken, then))
    assert out["retried"] == 0 and out["needs_new_analysis"] and "analyze the text again" in out["note"]
    assert saved.incomplete


def test_a_run_from_before_the_list_is_said_to_be(fake_services):
    async def old(engine, res):
        legacy = AnalysisResult.model_validate(
            res.model_dump(exclude={"failed_lookups", "failed_sources", "source_organism"})
            | {"incomplete": True, "notes": ["lookup failed: monarch did not answer for MONDO:0010679"]}
        )
        legacy.failed_lookups = None
        engine.store.save_run(legacy)
        return await engine.retry_run(res.run_id)

    _, out = analyze(then=old)
    assert out["retried"] == 0 and "saved before" in out["note"]


# ------------------------------------------------------------------ the command line
def test_retry_on_the_command_line(monkeypatch, capsys, fake_services):
    route = fake_services.get(url__regex=MONARCH)
    route.mock(return_value=DOWN)
    down = analyze()
    code, out = exit_code(monkeypatch, capsys, "retry", down.run_id, "--wait", "0")
    assert code == 4 and json.loads(out.out)["still_failing"]
    route.mock(side_effect=monarch)
    code, out = exit_code(monkeypatch, capsys, "retry", "--all", "--wait", "0")
    answer = json.loads(out.out)
    assert code == 0 and answer["retried"] == 1 and answer["still_failing"] == []
    code, out = exit_code(monkeypatch, capsys, "retry", "--all")
    assert code == 0 and json.loads(out.out)["retried"] == 0


def test_retry_needs_a_run(monkeypatch, capsys):
    code, out = exit_code(monkeypatch, capsys, "retry")
    assert code == 2 and "--all" in out.err


def test_the_interfaces_offer_it():
    from biogrounder import api, mcp_server

    assert "retry_failed_lookups" in Path(mcp_server.__file__).read_text(encoding="utf-8")
    assert '"/runs/{run_id}/retry"' in Path(api.__file__).read_text(encoding="utf-8")


def test_an_unknown_run(fake_services):
    async def go(engine, res):
        try:
            await engine.retry_run("nope")
        except KeyError as exc:
            return str(exc)

    _, said = analyze(then=go)
    assert "nope" in said


def test_a_fast_annotator_that_failed_is_listed(monkeypatch, fake_services):
    monkeypatch.setenv("BIOPORTAL_API_KEY", "k")
    fake_services.post(url__regex=r"https://data\.bioontology\.org/annotator.*").mock(return_value=Response(400))
    res = analyze()
    assert ("bioportal", "text annotator", "retry") in {(f.source, f.step, f.redo) for f in res.failed_lookups}
    assert not res.incomplete


def test_an_id_written_in_the_text_is_looked_up_again(fake_services):
    from .conftest import FakeAnthropic, mydisease
    from .test_core import make_engine, run
    from .test_hidden_failures import CHOICE, READING

    route = fake_services.get(url__regex=r"https://mydisease\.info/v1/query.*")
    route.mock(side_effect=lambda r: DOWN if "omim" in r.url.params.get("q", "").lower() else mydisease(r))
    text = "A boy with OMIM 310200 and Duchenne muscular dystrophy."

    async def go():
        engine = make_engine(FakeAnthropic([READING, CHOICE]))
        try:
            res = await engine.analyze(text)
            route.mock(side_effect=mydisease)
            out = await engine.retry_run(res.run_id, wait_seconds=0)
            return res, out, engine.store.get_run(res.run_id)
        finally:
            await engine.aclose()

    res, out, saved = run(go())
    assert ("mydisease", "ID in text", "OMIM 310200") in {(f.source, f.step, f.about) for f in res.failed_lookups}
    assert res.incomplete and out["still_failing"] == []
    [found] = saved.identifiers_in_text
    assert found["refers_to"]["curie"] == "MONDO:0010679" and not saved.incomplete
    assert not about(saved.notes, "OMIM 310200")


def test_retry_all_goes_on_past_a_run_it_cannot_read(monkeypatch, capsys, fake_services, knowledge_dir):
    fake_services.get(url__regex=MONARCH).mock(return_value=DOWN)
    down = analyze()
    code, out = exit_code(monkeypatch, capsys, "retry", down.run_id, "no-such-run", "--wait", "0")
    answer = json.loads(out.out)
    assert code == 4 and answer["errors"][0]["run_id"] == "no-such-run" and answer["runs"][0]["still_failing"]
