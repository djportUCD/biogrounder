"""A short abbreviation means different things in different texts. It is learned only from a person, a term that
only an abbreviation names is checked again, the full wording ranks above it, and an answer an AI app recorded is
unfinished until its check is done."""

from __future__ import annotations

import shutil

import pytest
from fastapi.testclient import TestClient

from biogrounder.api import create_app
from biogrounder.config import Settings
from biogrounder.models import Candidate, Correction, Mention, SupportVerdict
from biogrounder.ols import TermDetail
from biogrounder.pipeline import Engine
from biogrounder.textsim import is_abbreviation
from biogrounder.validation import NAMED, text_support

from .conftest import FakeAnthropic
from .test_core import make_engine, run

ALZHEIMER, ECZEMA = "MONDO:0004975", "MONDO:0004980"
SKIN = "AD skin lesions were itchy."
WEAK_TEXT = "Boys lose muscle strength early in childhood."
WEAK = {
    "mention": "lose muscle strength",
    "kind": "phenotype",
    "curie": "HP:0001324",
    "match_type": "exact",
    "confidence": 0.95,
}


@pytest.fixture(autouse=True)
def checking_is_on(knowledge_dir):
    """As it is for everyone: the shared test folder has it off."""
    cfg = knowledge_dir / "config.yaml"
    text = cfg.read_text(encoding="utf-8").replace("check_unnamed_terms: false", "check_unnamed_terms: true")
    cfg.write_text(text, encoding="utf-8")


def does(work, brain=None):
    async def go():
        engine = make_engine(brain) if brain else Engine(Settings())
        try:
            return await work(engine)
        finally:
            await engine.aclose()

    return run(go())


def disease(curie, label, *synonyms, score=1.0):
    return Candidate(curie=curie, label=label, ontology="mondo", synonyms=list(synonyms), score=score, source="ols")


def gene(number, label, *aliases, score=1.0):
    return Candidate(
        curie=f"NCBIGene:{number}",
        label=label,
        ontology="ncbigene",
        synonyms=list(aliases),
        score=score,
        source="mygene",
    )


def finds(engine, answers):
    """Searches answer from this table, whichever source is asked, and no helper is."""

    async def search(query, *_, **__):
        return [c.model_copy(deep=True) for c in answers.get(query, [])]

    async def resolve(curie):
        c = next((c for found in answers.values() for c in found if c.curie == curie), None)
        return TermDetail(**c.model_dump()) if c else None

    engine.ols.search = engine.genes.search = search
    engine.sources.helpers_for = lambda kind: []
    engine.sources.resolve = resolve


DISEASES = {
    "AD": [disease(ALZHEIMER, "Alzheimer disease", "AD")],
    "atopic dermatitis": [disease(ECZEMA, "atopic eczema", "atopic dermatitis")],
}


# ------------------------------------------------------------------ what an abbreviation is
@pytest.mark.parametrize(
    "said", ["AD", "RA", "p38", "LPS", "Nrf2", "HER2", "IL-6", "TNF-\u03b1", "iPSCs", "mTOR", "COPD"]
)
def test_these_are_abbreviations(said):
    assert is_abbreviation(said)


@pytest.mark.parametrize("said", ["mice", "ob/ob", "skin", "Lep", "AD mice", "obesity", "MAPK-activated", "", "22"])
def test_these_are_not(said):
    assert not is_abbreviation(said)


# ------------------------------------------------------------------ 1. learned only from a person
def learned_from(mention, kind="disease", curie="MONDO:0010679", text=None):
    async def work(e):
        text_ = text or f"{mention} was studied. Duchenne muscular dystrophy is severe."
        pick = {"mention": mention, "kind": kind, "curie": curie, "match_type": "exact", "confidence": 0.95}
        await e.record_client_analysis(text_, "", "", "", "", [], [pick])
        return [(x.phrase, x.curie) for x in e.store.list_dictionary("learned")]

    return does(work)


def test_an_abbreviation_is_not_learned_from_an_analysis(fake_services):
    assert learned_from("DMDx") == []
    assert learned_from("Duchenne's dystrophy") == [("Duchenne's dystrophy", "MONDO:0010679")]


def test_an_ai_cannot_teach_an_abbreviation_and_a_person_can(fake_services):
    async def work(e):
        by_ai = await e.learn_term("DMDx", "MONDO:0010679", "disease")
        by_person = await e.feedback(None, [Correction(mention="DMDx", correct_curie="MONDO:0010679", kind="disease")])
        return by_ai, by_person, [x.phrase for x in e.store.list_dictionary("confirmed")]

    by_ai, by_person, confirmed = does(work)
    assert "abbreviation" in by_ai["error"] and "refine_feedback" in by_ai["error"]
    assert by_person["problems"] == [] and confirmed == ["DMDx"]


@pytest.mark.parametrize(("status", "first"), [("learned", ECZEMA), ("confirmed", ALZHEIMER)])
def test_one_learned_before_does_not_decide_what_it_means_here(fake_services, status, first):
    async def work(e):
        finds(e, DISEASES)
        e.store.upsert_entry("AD", ALZHEIMER, status, kind="disease", label="Alzheimer disease")
        [g] = await e.ground([Mention(text="AD", kind="disease", query="atopic dermatitis")])
        return g, e.learning_context(SKIN)["dictionary"]

    g, shown = does(work)
    assert g.candidates[0].curie == first
    assert bool(shown) == (status == "confirmed")  # nor is it shown to the AI as what the phrase means


def test_one_learned_before_is_not_offered_to_others(knowledge_dir, tmp_path):
    from biogrounder.checks import local_improvements
    from biogrounder.knowledge import KnowledgeStore

    shared = tmp_path / "shared"
    shutil.copytree(knowledge_dir, shared)
    store = KnowledgeStore(knowledge_dir)
    for _ in range(3):
        store.upsert_entry("AD", ALZHEIMER, "learned", kind="disease")
        store.upsert_entry("senile plaques disease", ALZHEIMER, "learned", kind="disease")
    found = local_improvements(knowledge_dir, shared)["dictionary"]
    assert [e.phrase for e in found] == ["senile plaques disease"]


# ------------------------------------------------------------------ 2. checked again
def support(text, *synonyms, label="", **kw):
    return text_support(text, label, synonyms, "", False, **kw)


def test_a_term_only_an_abbreviation_names_is_not_named():
    text = "The p38 pathway was blocked."
    assert support(text, "p38", "PDIP38", mention="p38") == "abbreviation" not in NAMED
    assert (
        support(text + " Polymerase interacting protein 38.", "p38", "polymerase interacting protein 38") == "synonym"
    )
    assert support(text, "p38", own=["p38"]) == "synonym"  # a gene's official symbol is its name
    assert support(text, label="p38") == "label"


def test_a_gene_by_alias_is_checked_and_by_symbol_is_not(fake_services):
    poldip2 = gene(26073, "POLDIP2 (human): DNA polymerase delta interacting protein 2", "p38", "PDIP38")
    mapk14 = gene(1432, "MAPK14 (human): mitogen-activated protein kinase 14", "p38")

    async def work(e):
        async def get(curie):
            return {g.curie: g.model_copy(deep=True) for g in (poldip2, mapk14)}.get(curie)

        e.genes.get = get
        pick = {"kind": "gene", "match_type": "exact", "confidence": 0.95}
        picks = [
            pick | {"mention": "p38", "curie": poldip2.curie},
            pick | {"mention": "MAPK14", "curie": mapk14.curie},
        ]
        return await e.record_client_analysis("The p38 inhibitor blocked MAPK14.", "", "", "", "", [], picks)

    res = does(work)
    assert [a.text_support for a in res.annotations] == ["abbreviation", "synonym"]
    assert res.awaiting_check == [poldip2.curie]


def test_a_cell_lines_name_is_not_an_abbreviation():
    assert support("HepG2 cells were used.", "HepG2", kind="cell_line") == "synonym"


# ------------------------------------------------------------------ 3. the full wording ranks above it
P38 = {
    "MAPK14": [gene(1432, "MAPK14 (human): mitogen-activated protein kinase 14", "CSBP", "PRKM14")],
    "p38": [gene(26073, "POLDIP2 (human): DNA polymerase delta interacting protein 2", "p38", "PDIP38")],
}


def ranked(table, text, query, kind, **more):
    async def work(e):
        finds(e, table)
        [g] = await e.ground([Mention(text=text, kind=kind, query=query, **more)])
        return [c.curie for c in g.candidates]

    return does(work)


def test_the_full_wording_ranks_above_the_abbreviation(fake_services):
    table = P38 | {"MAPK14": [P38["MAPK14"][0].model_copy(update={"score": 0.5})]}
    assert ranked(table, "p38", "MAPK14", "gene") == ["NCBIGene:1432", "NCBIGene:26073"]
    assert ranked(table, "p38", "p38", "gene")[0] == "NCBIGene:26073"  # nothing says more
    assert ranked(table, "p38", "p38", "gene", alt_queries=["MAPK14"])[0] == "NCBIGene:1432"  # this does
    for alone in ("AD", ""):  # the full wording only among the alternatives
        assert ranked(DISEASES, "AD", alone, "disease", alt_queries=["atopic dermatitis"])[0] == ECZEMA
    worse = DISEASES | {"atopic dermatitis": [DISEASES["atopic dermatitis"][0].model_copy(update={"score": 0.2})]}
    assert ranked(worse, "AD", "atopic dermatitis", "disease")[0] == ECZEMA


def test_a_symbol_given_as_another_wording_is_not_an_abbreviation(fake_services):
    mapk11 = gene(5600, "MAPK11 (human): mitogen-activated protein kinase 11", "p38 MAP kinase")
    poldip2, mapk14 = P38["p38"][0], P38["MAPK14"][0].model_copy(update={"synonyms": ["p38"]})
    table = {"p38": [poldip2, mapk14], "p38 MAP kinase": [mapk11]}
    assert ranked(table, "p38", "p38 MAP kinase", "gene", alt_queries=["MAPK14"])[-1] == poldip2.curie


def test_an_abbreviation_still_counts_when_the_wording_finds_nothing(fake_services):
    table = {"HER2": [gene(2064, "ERBB2 (human): erb-b2 receptor tyrosine kinase 2", "HER2", "NEU")]}
    table["HER2 receptor kinase"] = [gene(1, "OTHER (human): receptor kinase", "RK")]
    assert ranked(table, "HER2", "HER2 receptor kinase", "gene")[0] == "NCBIGene:2064"


# ------------------------------------------------------------------ 4. unfinished until checked
def verdict(relation="exact", words="lose muscle strength", curie="HP:0001324"):
    return SupportVerdict(curie=curie, relation=relation, evidence_span=words, explanation="because")


def recorded(*verdicts, picks=(WEAK,), then=None):
    async def work(e):
        res = await e.record_client_analysis(WEAK_TEXT, "", "", "", "", [], list(picks))
        out = e.record_check(res.run_id, list(verdicts)) if verdicts else None
        if then:
            out = await then(e, res)
        learned = [x.phrase for x in e.store.list_dictionary("learned")]
        return res, out, e.store.get_run(res.run_id), learned

    return does(work)


def test_an_answer_is_unfinished_until_its_check_is_recorded(fake_services):
    before, _, _, learned = recorded()
    assert (before.status, before.awaiting_check, learned) == ("unfinished", ["HP:0001324"], [])
    assert before.references()["phenotypes"][0]["unchecked"] is True
    _, out, after, learned = recorded(verdict())
    assert (after.status, after.awaiting_check, after.annotations[0].backward_check) == ("auto", [], "exact")
    assert out["status"] == "auto" and learned == ["lose muscle strength"]  # held back until now
    assert "unchecked" not in after.references()["phenotypes"][0]
    assert not any("not named in the text" in n for n in after.notes)


def test_an_answer_whose_terms_are_named_is_finished_at_once(fake_services):
    named = WEAK | {"mention": "muscle weakness"}

    async def work(e):
        return await e.record_client_analysis("Muscle weakness was seen.", "", "", "", "", [], [named])

    res = does(work)
    assert (res.status, res.awaiting_check) == ("auto", [])


def test_a_check_that_fails_sends_the_run_to_review(fake_services):
    _, out, after, learned = recorded(verdict("related"))
    assert after.status == out["status"] == "needs_review" and learned == []
    assert after.annotations[0].confidence == 0.3 and any("read back" in r for r in after.review_reasons)
    # It cannot be talked out of it afterwards.
    _, out, after, _ = recorded(verdict("related"), then=lambda e, r: again(e, r))
    assert after.annotations[0].backward_check == "related" and after.status == "needs_review"


async def again(e, res):
    return e.record_check(res.run_id, [verdict("exact")])


def test_a_verdict_must_quote_the_text(fake_services):
    for words in ("", "not words of this text"):
        _, out, after, _ = recorded(verdict("exact", words))
        assert after.status == "unfinished" and after.awaiting_check == ["HP:0001324"], words
        assert "HP:0001324" in str(out["not_taken"])
    implied = WEAK | {"implied": True}
    _, _, after, _ = recorded(verdict("exact", ""), picks=(implied,))
    assert after.status == "auto"  # it is not in the text by design


def test_a_verdict_on_another_term_does_not_finish_it(fake_services):
    _, out, after, _ = recorded(verdict(curie="HP:0003701"))
    assert after.status == "unfinished" and "HP:0003701" in str(out["not_taken"])


def test_a_person_finishes_it_too(fake_services):
    async def confirm(e, res):
        return e.confirm_run(res.run_id)

    _, _, after, _ = recorded(then=confirm)
    assert (after.status, after.awaiting_check) == ("reviewed", [])


def test_a_scan_that_finds_the_term_finishes_it(fake_services):
    async def scan(e, res):
        hint = {"text": "x", "curie": "HP:0001324", "label": "Muscle weakness", "source": "s", "start": 0, "end": 1}

        async def annotate(text, **_):
            return {"annotators": ["s"], "hints": [hint]}

        e.sources.annotate = annotate
        return await e.complete_run(res.run_id, 5)

    _, _, after, learned = recorded(then=scan)
    assert (after.status, after.awaiting_check) == ("auto", []) and learned == ["lose muscle strength"]


def test_an_implied_term_the_scan_finds_is_finished_too(fake_services):
    async def scan(e, res):
        run_ = e.store.get_run(res.run_id)
        run_.outside_annotations = [{"curie": "HP:0001324", "text": "x", "source": "s"}]
        e._settle_check(run_)
        e.store.save_run(run_)

    _, _, after, _ = recorded(picks=(WEAK | {"implied": True},), then=scan)
    assert after.status == "auto"


def test_an_id_checked_again_after_an_outage_still_waits_for_its_check(fake_services):
    async def work(e):
        real, down = e.sources.resolve, [True]

        async def resolve(curie):
            if down[0]:
                raise RuntimeError("down")
            return await real(curie)

        e.sources.resolve = resolve
        res = await e.record_client_analysis(WEAK_TEXT, "", "", "", "", [], [WEAK])
        down[0] = False
        await e.retry_run(res.run_id, 5)
        return res, e.store.get_run(res.run_id)

    before, after = does(work)
    assert before.status == "needs_review"
    assert (after.status, after.awaiting_check) == ("unfinished", ["HP:0001324"])


def test_the_server_model_finishes_it_when_there_is_one(fake_services):
    said = {"verdicts": [verdict().model_dump()]}

    async def work(e):
        res = await e.record_client_analysis(WEAK_TEXT, "", "", "", "", [], [WEAK])
        await e.check_support(res.run_id)
        return res, e.store.get_run(res.run_id)

    before, after = does(work, FakeAnthropic([said]))
    assert (before.status, after.status) == ("unfinished", "auto")


def test_it_can_be_switched_off(fake_services, knowledge_dir):
    cfg = knowledge_dir / "config.yaml"
    text = cfg.read_text(encoding="utf-8").replace("check_unnamed_terms: true", "check_unnamed_terms: false")
    cfg.write_text(text, encoding="utf-8")
    before, *_ = recorded()
    assert before.status == "auto" and before.awaiting_check is None


def test_the_ai_app_is_given_what_to_check(fake_services):
    async def work(e):
        res = await e.record_client_analysis(WEAK_TEXT, "", "", "", "", [], [WEAK])
        return await e.to_check(res), await e.check_support(res.run_id)

    todo, checked = does(work)
    assert [t["curie"] for t in todo["to_check"]] == ["HP:0001324"] and todo["to_check"][0]["definition"]
    assert "record_check" in todo["next"] and "record_check" in checked["instructions"]


def test_the_check_is_recorded_over_rest(fake_services):
    said = dict.fromkeys(("summary", "function", "mechanism", "why"), "")
    body = {"text": WEAK_TEXT, "annotations": [WEAK], **said}
    with TestClient(create_app(Settings())) as api:
        made = api.post("/runs", json=body).json()
        assert made["status"] == "unfinished"
        assert [r["run_id"] for r in api.get("/runs", params={"status": "unfinished"}).json()["runs"]] == [
            made["run_id"]
        ]
        done = api.post(f"/runs/{made['run_id']}/check", json={"verdicts": [verdict().model_dump()]}).json()
        assert done["status"] == "auto" and api.post("/runs/none/check", json={"verdicts": []}).status_code == 404


def test_a_run_from_before_is_not_held(fake_services):
    async def work(e):
        res = await e.record_client_analysis(WEAK_TEXT, "", "", "", "", [], [WEAK])
        old = res.model_copy(update={"awaiting_check": None, "status": "auto"})
        e.store.save_run(old)
        await e.retry_run(res.run_id, 5)
        return e.store.get_run(res.run_id).status

    assert does(work) == "auto"


# ------------------------------------------------------------------ found by the review
def outage(text, pick, during=None, replaced=None):
    """Recorded while the ID's source is down, then asked again: (the run before, after, what `during` gave)."""

    async def work(e):
        real, down = e.sources.resolve, [True]

        async def resolve(curie):
            if down[0]:
                raise RuntimeError("down")
            return await real(curie)

        e.sources.resolve = resolve
        res = await e.record_client_analysis(text, "", "", "", "", [], [pick])
        out = (await e.to_check(res), e.record_check(res.run_id, [during])) if during else None
        if during and replaced:  # a verdict an earlier build took on a term nobody could read
            res.annotations[0].backward_check = "exact"
            e.store.save_run(res)
        down[0] = False
        answer = await e.retry_run(res.run_id, 5)
        return res, e.store.get_run(res.run_id), out, answer

    return does(work)


def test_a_named_term_is_not_held_after_an_outage(fake_services):
    _, after, _, _ = outage("Muscle weakness was seen.", WEAK | {"mention": "Muscle weakness"})
    assert (after.annotations[0].text_support, after.status, after.awaiting_check) == ("label", "auto", [])


def test_a_term_nobody_could_look_up_takes_no_verdict_yet(fake_services):
    _, after, (todo, said), answer = outage(WEAK_TEXT, WEAK, during=verdict())
    assert todo == {} and "retry_failed_lookups" in said["not_taken"][0]["why"]
    assert (after.status, after.annotations[0].backward_check) == ("unfinished", None)
    assert answer["awaiting_check"] == ["HP:0001324"]  # and the AI is told what to do next


def test_a_verdict_does_not_pass_to_the_id_that_replaces_it(fake_services):
    old = {"mention": "envelope", "kind": "cellular_component", "curie": "GO:0005636", "confidence": 0.95}
    _, after, _, _ = outage("The envelope was torn.", old, during=verdict(curie="GO:0005636"), replaced=True)
    assert after.annotations[0].curie != "GO:0005636" and after.annotations[0].backward_check is None


def test_a_failed_check_is_not_undone_by_a_retry():
    from biogrounder.pipeline import _made_by_check

    reason = "'x' -> HP:1: read back from its definition, the term is related (its sign was not found in the text)"
    assert not _made_by_check(reason, "x") and _made_by_check("'x': HP:1 not found at its source; dropped", "x")


def test_an_abbreviation_with_a_word_that_says_nothing_more_is_one_too(fake_services):
    for said in ("DMDx patients", "DMDx mice", "the DMDx model"):
        assert learned_from(said) == [], said
    assert learned_from("DMDx muscle wasting") == [("DMDx muscle wasting", "MONDO:0010679")]

    async def work(e):
        finds(e, {"AD patients": DISEASES["AD"], **DISEASES})
        e.store.upsert_entry("AD patients", ALZHEIMER, "learned", kind="disease")
        [g] = await e.ground([Mention(text="AD patients", kind="disease", query="atopic dermatitis")])
        return g.candidates[0].prior, e.learning_context("AD patients had itchy skin.")["dictionary"]

    assert does(work) == (None, [])


def test_strains_and_cell_lines_can_be_taught(fake_services):
    assert not is_abbreviation("C57BL/6") and not is_abbreviation("BALB/c")

    async def work(e):
        finds(e, {"x": [Candidate(curie="Cellosaurus:CVCL_0030", label="HeLa", ontology="cellosaurus")]})
        return await e.learn_term("HeLaX", "Cellosaurus:CVCL_0030")  # no kind given

    assert "entry" in does(work)


def test_a_lookup_says_which_entries_count_for_nothing(fake_services):
    async def work(e):
        e.store.upsert_entry("AD", ALZHEIMER, "learned", kind="disease")
        e.store.upsert_entry("ob/ob", "MP:0001261", "learned", kind="phenotype")
        return e.lookup_phrase("AD"), e.lookup_phrase("ob/ob")

    [ad], [ob] = does(work)
    assert "until a person confirms it" in ad["effect"] and "effect" not in ob


def test_an_older_run_is_told_no_more_than_is_true(fake_services):
    note = "1 chosen term(s) are not named in the text (HP:0001324), so they rest on judgement alone."

    async def work(e):
        res = await e.record_client_analysis(WEAK_TEXT, "", "", "", "", [], [WEAK])
        old = res.model_copy(update={"awaiting_check": None, "status": "auto", "notes": [note]})
        e._settle_check(old)
        before = list(old.notes)
        old.annotations[0].text_support = "annotator"
        e._settle_check(old)
        return before, old

    before, old = does(work)
    assert len(before) == 1 and "unfinished" not in before[0] and "HP:0001324" in before[0]
    assert old.notes == [] and old.status == "auto"


def test_switching_the_check_off_frees_a_run_that_waits(fake_services, knowledge_dir):
    async def work(e):
        res = await e.record_client_analysis(WEAK_TEXT, "", "", "", "", [], [WEAK])
        e.store.config["check_unnamed_terms"] = False
        e._settle_check(res)
        return res

    assert does(work).status == "auto"
