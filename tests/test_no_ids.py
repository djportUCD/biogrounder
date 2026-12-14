"""An answer that gave no term an ID goes to a person, and says so, whoever did the reading. The reason names
what the outside text annotators found, as far as they have answered."""

from __future__ import annotations

import pytest

from biogrounder.models import Correction

from .test_core import CHOICE, READING, FakeAnthropic, make_engine, run

TEXT = "Loss of dystrophin at the sarcolemma causes Duchenne muscular dystrophy."
NOTHING_READ = {**READING, "mentions": []}
DECLINED = {
    "decisions": [
        {"mention_index": i, "curie": None, "match_type": "none", "confidence": 0.0, "rationale": "no"}
        for i in range(len(READING["mentions"]))
    ]
}
FOUND = {"text": "Duchenne", "curie": "MONDO:0010679", "label": "Duchenne muscular dystrophy", "source": "x"}
UNNAMED = {"text": "rs1", "curie": "dbSNP:rs1", "label": "", "source": "x"}


def engine_does(work, *answers, hints=(), warnings=()):
    """Run `work` on an engine whose text annotators find `hints`."""

    async def go():
        engine = make_engine(FakeAnthropic(list(answers)))

        async def annotate(text, fast_only=False, slow_only=False, kept_only=False):
            if fast_only:
                return {"annotators": [], "hints": []}
            return {"annotators": ["x"], "hints": [dict(h) for h in hints], "warnings": list(warnings)}

        engine.sources.annotate = annotate
        engine.sources.annotators_active = lambda: True
        try:
            return await work(engine)
        finally:
            await engine.aclose()

    return run(go())


def no_id_reasons(result):
    return [r for r in result.review_reasons if r.startswith("no term was given an ID")]


@pytest.mark.parametrize(
    ("reading", "choice", "says"),
    [
        (NOTHING_READ, {"decisions": []}, "nothing to look up was read from the text"),
        (READING, DECLINED, f"{len(READING['mentions'])} phrase(s) were read"),
    ],
)
def test_an_analysis_without_ids_goes_to_review(knowledge_dir, fake_services, reading, choice, says):
    res = engine_does(lambda e: e.analyze(TEXT), reading, choice, hints=[FOUND, UNNAMED])
    [reason] = no_id_reasons(res)
    assert res.status == "needs_review" and says in reason
    assert "Duchenne muscular dystrophy, dbSNP:rs1" in reason  # what the annotators found; an ID where no name


def test_the_reason_stands_when_the_annotators_found_nothing(knowledge_dir, fake_services):
    res = engine_does(lambda e: e.analyze(TEXT), NOTHING_READ, {"decisions": []})
    [reason] = no_id_reasons(res)
    assert res.status == "needs_review" and "annotators" not in reason


def test_one_id_is_enough(knowledge_dir, fake_services):
    res = engine_does(lambda e: e.analyze(TEXT), READING, CHOICE, hints=[FOUND])
    assert any(a.curie for a in res.annotations) and no_id_reasons(res) == []


def test_an_empty_answer_from_the_calling_ai_is_found_in_the_review_queue(knowledge_dir, fake_services):
    async def work(e):
        res = await e.record_client_analysis(TEXT, "", "", "", "", [], [])
        return res, [r["run_id"] for r in e.store.list_runs(status="needs_review")]

    res, queue = engine_does(work)
    assert res.run_id in queue and len(no_id_reasons(res)) == 1


def test_a_later_scan_updates_the_reason_and_flags_an_older_run(knowledge_dir, fake_services):
    async def work(e):
        res = await e.record_client_analysis(TEXT, "", "", "", "", [], [])
        older = res.model_copy(update={"run_id": e.store.new_run_id(), "status": "auto", "review_reasons": []})
        e.store.save_run(older)  # as 0.3.5 saved it
        out = []
        for r in (res, older):
            await e.complete_run(r.run_id)
            await e.complete_run(r.run_id)  # asking twice changes nothing more
            out.append(e.store.get_run(r.run_id))
        return out

    for res in engine_does(work, hints=[FOUND]):
        [reason] = no_id_reasons(res)
        assert res.status == "needs_review" and "Duchenne muscular dystrophy" in reason


def test_a_persons_review_is_not_undone(knowledge_dir, fake_services):
    async def work(e):
        res = await e.record_client_analysis(TEXT, "", "", "", "", [], [])
        e.confirm_run(res.run_id)  # 'nothing here to identify' is right
        await e.complete_run(res.run_id)
        return e.store.get_run(res.run_id)

    res = engine_does(work, hints=[FOUND])
    assert res.status == "reviewed" and res.review_reasons == []


def corrected(*corrections, annotations=()):
    async def work(e):
        res = await e.record_client_analysis(TEXT, "", "", "", "", [], list(annotations))
        answer = await e.feedback(res.run_id, list(corrections))
        return answer, e.store.get_run(res.run_id)

    return engine_does(work)


DISEASE = Correction(mention="Duchenne muscular dystrophy", correct_curie="MONDO:0010679")


def test_a_correction_adds_the_term_the_reading_missed(knowledge_dir, fake_services):
    _, run_ = corrected(DISEASE)
    [a] = run_.annotations
    assert (a.mention, a.curie, a.label, a.kind) == (
        "Duchenne muscular dystrophy",
        "MONDO:0010679",
        "Duchenne muscular dystrophy",
        "disease",
    )
    assert a.codes["OMIM"] == ["310200"] and a.text_support == "label" and a.confidence == 1.0
    assert a.rationale.startswith("[curator]") and run_.status == "reviewed" and run_.review_reasons == []


def test_a_second_phrase_for_a_term_of_the_run_is_listed_with_it(knowledge_dir, fake_services):
    _, run_ = corrected(DISEASE, Correction(mention="DMD", correct_curie="MONDO:0010679"))
    [a] = run_.annotations
    assert a.other_mentions == ["DMD"]


def test_a_correction_that_failed_leaves_the_empty_run_in_the_queue(knowledge_dir, fake_services):
    answer, run_ = corrected(Correction(mention="dystrophin", correct_curie="MONDO:9999999"))
    assert answer["problems"] and answer["run_status"] == run_.status == "needs_review"
    assert len(no_id_reasons(run_)) == 1


def test_reading_back_a_run_without_terms_asks_no_model(knowledge_dir, fake_services):
    async def work(e):
        res = await e.record_client_analysis(TEXT, "", "", "", "", [], [])
        await e.complete_run(res.run_id)
        return await e.check_support(res.run_id)  # the fake model has no answer to give: a call would fail

    out = engine_does(work, hints=[FOUND])
    assert out["terms"] == [] and out["checked_by"] is None
    assert "nothing to read back" in out["note"] and out["possibly_missed"][0]["curie"] == "MONDO:0010679"


def test_many_found_terms_are_not_miscounted(knowledge_dir, fake_services):
    many = [FOUND | {"curie": f"MONDO:{n}", "label": f"L{n}"} for n in range(60)]
    res = engine_does(lambda e: e.analyze(TEXT), NOTHING_READ, {"decisions": []}, hints=many)
    assert no_id_reasons(res)[0].endswith("L0, L1, L2, L3, L4 and others")  # possibly_missed keeps only 30
