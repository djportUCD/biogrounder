"""Offline tests for release 0.3.1: every phrase given one ID counts on its own (learned, confirmed, shown and
checked), a text is sent to PubTator's queue once and its job is not lost, and four small repairs to the
folder that follows releases and to the backward check."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from urllib.parse import parse_qs

import httpx
from httpx import Response

from biogrounder import config, pipeline, seeding
from biogrounder.brain import check_prompt
from biogrounder.config import Settings
from biogrounder.knowledge import KnowledgeStore, _atomic_write
from biogrounder.models import AnalysisResult, Annotation, Correction
from biogrounder.pipeline import Engine, _leave_the_others, _merge_same_id

from . import conftest
from .conftest import FakeAnthropic
from .test_confidence import _folder, _verdict
from .test_core import make_engine
from .test_trial_fixes import CHOICE, HEPATOCYTE, READING, TEXT, _mention

TAB, NL = chr(9), chr(10)


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ two phrases, one ID
def _choice(match_type: str, confidence: float) -> dict:
    """The shipped choice, with 'loss of strength' (listed under 'Weak muscles') chosen this way."""
    decisions = [dict(d) for d in CHOICE["decisions"]]
    decisions[2] |= {"match_type": match_type, "confidence": confidence}
    return CHOICE | {"decisions": decisions}


def test_a_phrase_listed_under_another_is_learned_shown_and_confirmed_on_its_own(
    knowledge_dir, fake_services, monkeypatch
):
    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)

    async def go():
        engine = make_engine(FakeAnthropic([READING, _choice("broader", 0.95), READING, _choice("exact", 0.8)]))
        broader = await engine.analyze(TEXT)
        unsure = await engine.analyze(TEXT)
        engine.brain = make_engine(FakeAnthropic([READING, _choice("exact", 0.9)])).brain
        sure = await engine.analyze(TEXT)
        before = [e.status for e in engine.store.entries_for_phrase("loss of strength", "phenotype")]
        confirmed = engine.confirm_run(unsure.run_id)
        after = [e.status for e in engine.store.entries_for_phrase("loss of strength", "phenotype")]
        await engine.aclose()
        return broader, unsure, sure, before, confirmed, after

    broader, unsure, sure, before, confirmed, after = run(go())

    def learned(res) -> list[str]:
        return [row.split(" (")[0] for row in res.learned]

    for res in (broader, unsure, sure):
        # The annotation is named for the phrase that matched exactly, however sure the model was of the other.
        assert res.annotations[1].mention == "Weak muscles" and res.annotations[1].match_type == "exact"
        assert res.annotations[1].other_mentions == ["loss of strength"]
        # The answer shows both phrases, not only the one the annotation is named for.
        assert res.references()["phenotypes"][0]["other_mentions"] == ["loss of strength"]
    # A phrase is learned as it was itself chosen: not when its own match was broader or its confidence low,
    # whatever the phrase it is listed under scored.
    assert "Weak muscles -> HP:0001324" in learned(broader)
    assert not any(row.startswith("loss of strength") for row in learned(broader) + learned(unsure))
    assert "loss of strength -> HP:0001324" in learned(sure)
    # A person confirming a run confirms every phrase in it: the hepatocytes, and both phrases for weakness.
    assert before == ["learned"] and confirmed["confirmed"] == 3 and after == ["confirmed"]


def test_a_correction_to_one_phrase_does_not_carry_the_phrases_listed_under_it(
    knowledge_dir, fake_services, monkeypatch
):
    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)

    async def go():
        engine = make_engine(FakeAnthropic([READING, CHOICE, READING, CHOICE]))
        res = await engine.analyze(TEXT)
        await engine.feedback(res.run_id, [Correction(mention="Weak muscles", correct_curie="HP:0003701")])
        corrected = engine.store.get_run(res.run_id)
        engine.confirm_run(res.run_id)
        entries = {
            (e.phrase, e.curie, e.status)
            for phrase in ("Weak muscles", "loss of strength")
            for e in engine.store.entries_for_phrase(phrase, "phenotype")
        }
        other = await engine.analyze(TEXT)
        await engine.feedback(other.run_id, [Correction(mention="Weak muscles", wrong_curie="HP:0001324")])
        rejected = engine.store.get_run(other.run_id)
        await engine.aclose()
        return corrected, entries, rejected

    corrected, entries, rejected = run(go())
    # 'loss of strength' was given HP:0001324, not the ID its neighbor was corrected to: it keeps its own.
    by = {a.mention: a for a in corrected.annotations}
    assert by["Weak muscles"].curie == "HP:0003701" and by["Weak muscles"].other_mentions == []
    assert by["Weak muscles"].other_mention_choices == []
    assert by["loss of strength"].curie == "HP:0001324"
    # And it is shown as it was itself chosen (0.8, for the reason given for it), not as its neighbor was (0.9).
    own = by["loss of strength"]
    assert (own.match_type, own.confidence, own.rationale, own.text_support) == ("exact", 0.8, "same", "mention")
    assert ("loss of strength", "HP:0001324", "confirmed") in entries
    assert ("Weak muscles", "HP:0003701", "confirmed") in entries
    assert not any(phrase == "loss of strength" and curie == "HP:0003701" for phrase, curie, _ in entries)
    # The same when the ID is taken away from the phrase the annotation is named for.
    by = {a.mention: a for a in rejected.annotations}
    assert by["Weak muscles"].curie is None and by["loss of strength"].curie == "HP:0001324"
    assert by["loss of strength"].confidence == 0.8


def test_a_run_keeps_how_each_listed_phrase_was_chosen():
    def ann(mention: str, match_type: str, confidence: float, why: str) -> Annotation:
        made = Annotation(mention=mention, kind="phenotype", curie="HP:0001324", text_support="mention")
        made.match_type, made.confidence, made.rationale = match_type, confidence, why
        return made

    # The same words given the ID twice keep the stronger of the two, in whichever order they came.
    for twice in ([("broader", 0.5), ("exact", 0.9)], [("exact", 0.9), ("broader", 0.5)]):
        named = Annotation(mention="Muscle weakness", kind="phenotype", curie="HP:0001324", text_support="label")
        (one,) = _merge_same_id([named, *(ann("loss of strength", m, c, "x") for m, c in twice)], [], 0.6)
        assert [(c.match_type, c.confidence) for c in one.other_mention_choices] == [("exact", 0.9)]

    three = [ann("Weak muscles", "exact", 0.9, "a"), ann("reduced power", "broader", 0.7, "b")]
    three.append(ann("loss of strength", "exact", 0.95, "c"))
    (merged,) = _merge_same_id(three, [], 0.6)
    assert merged.mention == "loss of strength" and set(merged.other_mentions) == {"Weak muscles", "reduced power"}
    kept = {c.mention: (c.match_type, c.confidence, c.rationale) for c in merged.other_mention_choices}
    assert kept == {"Weak muscles": ("exact", 0.9, "a"), "reduced power": ("broader", 0.7, "b")}

    # They are saved with the run, so a correction made another day still finds them.
    merged.backward_check = "related"  # the second look did not let the term stand, for any of its phrases
    run = AnalysisResult(run_id="r1", created="2026-12-08", text="t", annotations=[merged])
    run = AnalysisResult.model_validate_json(run.model_dump_json())
    host = run.annotations[0]
    _leave_the_others(run, host)
    assert host.other_mentions == [] and len(run.annotations) == 2
    left = run.annotations[1]
    # The annotation that keeps the ID is named for the strongest of the phrases left, not the last listed.
    assert left.mention == "Weak muscles" and left.other_mentions == ["reduced power"]
    assert left.curie == "HP:0001324" and [c.mention for c in left.other_mention_choices] == ["reduced power"]
    chosen = kept[left.mention]
    assert left.match_type == chosen[0] and left.rationale == chosen[2]
    assert left.confidence == 0.3 and left.model_confidence == chosen[1]  # capped, as the check capped its host

    # A run saved before these were kept shows the phrase as its host was chosen, as it always did.
    old = ann("Weak muscles", "exact", 0.9, "a")
    old.other_mentions = ["reduced power"]
    run = AnalysisResult(run_id="r2", created="2026-12-08", text="t", annotations=[old])
    _leave_the_others(run, old)
    assert (run.annotations[1].mention, run.annotations[1].confidence) == ("reduced power", 0.9)

    # A phrase takes its own quoted evidence with it; an outside annotator's find holds for the ID, so for it too.
    host, listed = ann("tiredness on stairs", "exact", 0.9, "a"), ann("leg trouble", "exact", 0.8, "b")
    host.evidence, host.text_support, listed.text_support = "tired quickly on the stairs", "quote", "none"
    (both,) = _merge_same_id([host, listed], [], 0.6)
    both.text_support = "annotator"
    run = AnalysisResult(run_id="r3", created="2026-12-08", text="t", annotations=[both])
    _leave_the_others(run, both)
    assert (run.annotations[1].mention, run.annotations[1].evidence) == ("leg trouble", "")
    assert run.annotations[1].text_support == "annotator"

    # Two phrases that differ only in their letters' case each keep their own record.
    cased = [ann("Weak muscles", "exact", 0.9, "a"), ann("Loss of Strength", "broader", 0.5, "b")]
    cased.append(ann("loss of strength", "exact", 0.8, "c"))
    for a in cased[1:]:
        a.text_support = "none"
    (merged,) = _merge_same_id(cased, [], 0.6)
    run = AnalysisResult(run_id="r4", created="2026-12-08", text="t", annotations=[merged])
    _leave_the_others(run, merged, 0.6)
    left = run.annotations[1]
    assert (left.mention, left.match_type, left.confidence) == ("loss of strength", "exact", 0.8)
    assert [(c.mention, c.match_type) for c in left.other_mention_choices] == [("Loss of Strength", "broader")]


def test_which_of_two_phrases_names_the_annotation():
    def pair(broader: float, exact: float) -> Annotation:
        made = [
            Annotation(mention="Weak muscles", kind="phenotype", curie="HP:0001324", text_support="mention"),
            Annotation(mention="loss of strength", kind="phenotype", curie="HP:0001324", text_support="mention"),
        ]
        made[0].match_type, made[0].confidence = "broader", broader
        made[1].match_type, made[1].confidence = "exact", exact
        (merged,) = _merge_same_id(made, [], 0.6)
        return merged

    # An exact match names the annotation when the model was sure enough of it to pass review ...
    sure = pair(0.95, 0.7)
    assert (sure.mention, sure.match_type, sure.confidence) == ("loss of strength", "exact", 0.7)
    # ... and a doubtful one does not push a confident broader match, and the run, into review.
    unsure = pair(0.95, 0.3)
    assert (unsure.mention, unsure.match_type, unsure.confidence) == ("Weak muscles", "broader", 0.95)
    assert unsure.other_mentions == ["loss of strength"]


def test_words_said_twice_are_learned_once_and_not_after_a_broader_verdict(knowledge_dir, fake_services):
    def result(check: str | None):
        made = [
            Annotation(mention=m, kind="phenotype", curie="HP:0001324", label="Muscle weakness", confidence=0.9)
            for m in ("Weak muscles", "loss of strength", "Loss of Strength")
        ]
        for a in made:
            a.match_type, a.text_support, a.id_check = "exact", "mention", "ok"
        (merged,) = _merge_same_id(made, [], 0.6)
        merged.backward_check = check
        text = "Weak muscles, a loss of strength. Loss of Strength was scored."
        return AnalysisResult(run_id="r1", created="2026-12-08", text=text, annotations=[merged])

    async def go():
        engine = Engine(Settings())
        first = engine.learn_from(result("broader"), "usage")
        second = engine.learn_from(result(None), "usage")
        await engine.aclose()
        return first, second

    first, second = run(go())
    # The backward check judged the term for every phrase: when it did not let it stand, the others are not learned.
    assert not any("strength" in row.lower() for row in first)
    # The same words in other letters are one phrase: seen once in this text, not twice.
    assert [row for row in second if "strength" in row.lower()] == ["loss of strength -> HP:0001324 (learned, x1)"]


def test_the_backward_check_is_told_every_phrase_a_term_was_chosen_for(knowledge_dir, fake_services, monkeypatch):
    asked = check_prompt("t", [{"curie": "HP:1", "label": "L", "mention": "a", "other_mentions": ["b", "c"]}])[1]
    assert '(chosen for: "a", and for: "b", and for: "c")' in asked

    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)
    cfg = knowledge_dir / "config.yaml"
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("check_unnamed_terms: false", "check_unnamed_terms: true"),
        encoding="utf-8",
    )
    fake = FakeAnthropic([READING, CHOICE, _verdict("exact", "Weak muscles")])

    async def go():
        engine = make_engine(fake)
        res = await engine.analyze(TEXT)
        await engine.aclose()
        return res

    res = run(go())
    assert res.annotations[1].backward_check == "exact"
    assert 'chosen for: \\"Weak muscles\\", and for: \\"loss of strength\\"' in json.dumps(fake.requests[2])


def test_terms_past_the_limit_of_the_backward_check_are_named(knowledge_dir, fake_services, monkeypatch):
    cfg = knowledge_dir / "config.yaml"
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("check_unnamed_terms: false", "check_unnamed_terms: true"),
        encoding="utf-8",
    )
    monkeypatch.setitem(conftest.SEARCH, "proximal weakness", ["HP:0003701"])
    monkeypatch.setattr(pipeline, "CHECK_LIMIT", 1)
    reading = READING | {
        "mentions": [
            _mention("loss of power", "phenotype", "muscle weakness"),
            _mention("weak shoulders", "phenotype", "proximal weakness"),
        ]
    }
    choice = {
        "decisions": [
            {"mention_index": 0, "curie": "HP:0001324", "match_type": "exact", "confidence": 0.9, "rationale": "r"},
            {"mention_index": 1, "curie": "HP:0003701", "match_type": "exact", "confidence": 0.9, "rationale": "r"},
        ],
        "notes": "",
    }

    async def go():
        engine = make_engine(FakeAnthropic([reading, choice, _verdict("exact", "loss of power")]))
        res = await engine.analyze("The boy had a loss of power and weak shoulders.")
        await engine.aclose()
        return res

    res = run(go())
    first, second = res.annotations
    assert first.backward_check == "exact" and second.backward_check is None
    assert any("at most 1 terms a run; 1 more" in n and "HP:0003701" in n for n in res.notes)


# ------------------------------------------------------------------ PubTator's queue
ROWS = NL.join(["00000|t|x", "00000|a|-NoAbstract-", TAB.join(["00000", "0", "3", "DMD", "Gene", "1756"])]) + NL
BASE = r"https://www\.ncbi\.nlm\.nih\.gov/CBBresearch/Lu/Demo/RESTful/"
SENTENCE = "DMD is mutated in these boys."


def not_ready() -> Response:
    return Response(400, text="<!DOCTYPE html><html></html>")  # what the live service says while a job is queued


class Queue:
    """PubTator's text queue, scripted: what each submit and each poll is answered. Unscripted submits get a
    job id; unscripted polls get the result once `ready`."""

    def __init__(self, router, submits=(), polls=(), ready: bool = True):
        self.submits, self.polls, self.ready = list(submits), list(polls), ready
        self.submitted: list[str] = []
        self.asked: list[str] = []
        router.post(url__regex=BASE + r"request\.cgi").mock(side_effect=self.request)
        router.post(url__regex=BASE + r"retrieve\.cgi").mock(side_effect=self.retrieve)

    def request(self, request):
        self.submitted.append(parse_qs(request.content.decode())["text"][0])
        return self.submits.pop(0) if self.submits else Response(200, json={"id": f"JOB{len(self.submitted)}"})

    def retrieve(self, request):
        self.asked.append(parse_qs(request.content.decode())["id"][0])
        answer = self.polls.pop(0) if self.polls else (Response(200, text=ROWS) if self.ready else not_ready())
        if isinstance(answer, Exception):
            raise answer
        return answer


def _genes(scan: dict) -> list[str]:
    assert scan["status"] == "done", scan
    return [h["curie"] for h in scan["hints"]]


def test_a_text_is_sent_to_the_queue_once_and_its_result_is_kept(knowledge_dir, fake_services):
    queue = Queue(fake_services, polls=[not_ready()])

    async def go():
        engine = Engine(Settings())
        first = await engine.scan_text(SENTENCE, wait_seconds=5)
        again = await engine.scan_text(SENTENCE, wait_seconds=5)
        await engine.aclose()
        later = Engine(Settings())  # another process, another day
        third = await later.scan_text(SENTENCE, wait_seconds=5)
        sent, kept = list(queue.submitted), file.read_text(encoding="utf-8")
        # The file is what is believed: without it the text is read anew, by a server that is running too.
        file.unlink()
        anew = await later.scan_text(SENTENCE, wait_seconds=5)
        # An entry that could never run out (a time in the future) or is of another shape counts for nothing.
        (key,) = json.loads(file.read_text(encoding="utf-8"))
        for odd in ({"rows": "x", "at": time.time() + 10**6}, {"rows": None, "session": "S", "at": time.time()}):
            file.write_text(json.dumps({key: odd}), encoding="utf-8")
            assert _genes(await later.scan_text(SENTENCE, wait_seconds=5)) == ["NCBIGene:1756"]
        # A file that is there and cannot be read just now is not taken for an empty one, and not overwritten.
        whole = file.read_text(encoding="utf-8")
        file.unlink()
        file.mkdir()
        assert _genes(await later.scan_text(SENTENCE, wait_seconds=5)) == ["NCBIGene:1756"]
        assert _genes(await later.scan_text("Another sentence.", wait_seconds=5)) == ["NCBIGene:1756"]
        file.rmdir()
        file.write_text(whole, encoding="utf-8")
        await later.aclose()
        return (first, again, third, anew), sent, kept

    file = knowledge_dir / "runs" / "scans" / "pubtator_text.json"
    scans, sent, kept = run(go())
    for scan in scans:
        assert _genes(scan) == ["NCBIGene:1756"]
    assert sent == [SENTENCE] and queue.asked[:2] == ["JOB1", "JOB1"]
    # Once, once more without the file, once for each odd entry; the unreadable file cost no new job for it.
    assert queue.submitted == [SENTENCE] * 4 + ["Another sentence."]
    (entry,) = json.loads(kept).values()
    assert "DMD" in entry["rows"] and SENTENCE not in kept  # the rows that came back, under a hash of the text
    assert KnowledgeStore(knowledge_dir).list_runs() == []  # and it is not taken for a saved run


def test_a_job_an_earlier_run_sent_is_asked_for_before_a_new_one_is_sent(knowledge_dir, fake_services):
    queue = Queue(fake_services, ready=False)
    kept = knowledge_dir / "runs" / "scans" / "pubtator_text.json"

    async def go():
        gone = Engine(Settings())  # a run that ends while its job is still queued
        waiting = await gone.scan_text(SENTENCE, wait_seconds=0.2)
        await gone.aclose()
        asked_then = len(queue.asked)
        await asyncio.sleep(0.1)
        assert len(queue.asked) == asked_then  # closing the engine stopped the polling
        queue.ready = True
        back = Engine(Settings())
        collected = await back.scan_text(SENTENCE, wait_seconds=5)
        await back.aclose()

        # A job the service no longer knows is answered like one that is not ready. One that has had its time
        # is asked for once, and then the text is sent again.
        (key,) = json.loads(kept.read_text(encoding="utf-8"))
        kept.write_text(json.dumps({key: {"session": "FORGOTTEN", "at": time.time() - 1000}}), encoding="utf-8")
        queue.polls, queue.asked = [not_ready()], []
        new = Engine(Settings())
        resent = await new.scan_text(SENTENCE, wait_seconds=5)
        await new.aclose()
        return waiting, collected, resent

    waiting, collected, resent = run(go())
    assert waiting["status"] == "running"
    assert _genes(collected) == ["NCBIGene:1756"] and _genes(resent) == ["NCBIGene:1756"]
    assert queue.submitted == [SENTENCE, SENTENCE]  # once by the first run, once for the forgotten job
    assert queue.asked == ["FORGOTTEN", "JOB2"]


def test_a_passing_error_from_the_queue_does_not_end_the_scan(knowledge_dir, fake_services):
    queue = Queue(
        fake_services,
        submits=[Response(502, text="<html>try again</html>")],
        polls=[
            httpx.ReadTimeout("slow"),
            Response(502, text="<html></html>"),
            Response(200, text="<html>" + TAB + "<body>a page, not a result</body></html>"),
            not_ready(),
            # The line that repeats the text is not an annotation row, whatever the text holds.
            Response(200, text=TAB.join(["00000|t|a pasted", "1", "2", "table", "row", "here"]) + NL + ROWS[10:]),
        ],
    )

    async def go():
        engine = Engine(Settings())
        scan = await engine.scan_text(SENTENCE, wait_seconds=10)
        queue.submits = [Response(400, text="bad request")]
        refused = await engine.scan_text("Another text.", wait_seconds=5)
        queue.submits = [Response(200, text="<html>not the id</html>")]
        unclear = await engine.scan_text("A third text.", wait_seconds=5)
        queue.submits = [Response(504, text="<html>gateway timeout</html>")]
        late = await engine.scan_text("A fourth text.", wait_seconds=5)
        await engine.aclose()
        return scan, refused, unclear, late

    scan, refused, unclear, late = run(go())
    assert _genes(scan) == ["NCBIGene:1756"]
    assert queue.submitted[:2] == [SENTENCE] * 2 and len(queue.asked) == 5
    kept = (knowledge_dir / "runs" / "scans" / "pubtator_text.json").read_text(encoding="utf-8")
    assert "DMD" in kept and "pasted" not in kept
    # A refusal is not tried again, and neither is an answer that may mean the text was taken: sending it
    # again could queue it twice.
    assert refused["hints"] == [] and "submit failed (400)" in refused["warnings"][0]
    assert "unexpected submit answer" in unclear["warnings"][0] and "submit failed (504)" in late["warnings"][0]
    assert queue.submitted[2:] == ["Another text.", "A third text.", "A fourth text."]


def test_an_answer_that_stops_waiting_does_not_stop_the_job(knowledge_dir, fake_services, monkeypatch):
    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)
    cfg = knowledge_dir / "config.yaml"
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("scan_wait_seconds: 120", "scan_wait_seconds: 0.2"), encoding="utf-8"
    )
    queue = Queue(fake_services, ready=False)

    async def go():
        engine = make_engine(FakeAnthropic([READING, CHOICE, READING, CHOICE]))
        first = await engine.analyze(TEXT)
        queue.ready = True
        await asyncio.sleep(1.5)  # nobody is waiting, and the job still collects its result
        asked = len(queue.asked)
        again = await engine.analyze(TEXT)
        await engine.aclose()
        return first, again, asked

    first, again, asked = run(go())
    assert any("slow text scan: had not answered" in n and "The job is remembered" in n for n in first.notes)
    assert first.outside_annotations == []
    assert [h["curie"] for h in again.outside_annotations] == ["NCBIGene:1756"]
    assert not any(n.startswith("slow text scan") for n in again.notes)
    assert queue.submitted == [TEXT] and len(queue.asked) == asked  # the second answer cost the queue nothing


# ------------------------------------------------------------------ the folder that follows releases
def test_the_record_of_what_a_folder_received_survives_odd_states(tmp_path, monkeypatch):
    release, mine = tmp_path / "release", tmp_path / "mine"
    _folder(release, {"a": "Rule A.", "c": "Rule C."}, ["one", "two"])
    _folder(mine / config.SHIPPED, {"a": "Rule A."}, ["one"])
    _folder(mine, {"a": "Rule A.", "c": "My own rule C."}, ["one", "two"])  # the owner had c and two already
    monkeypatch.setattr(config, "SEED_KNOWLEDGE", release)
    record = mine / config.SHIPPED / seeding.RECEIVED

    # A record of another shape counts as far as it can be read, and one that cannot be read as empty.
    record.write_text('{"release": "0.0.1", "guidelines": 5, "examples": ["one", 3]}', encoding="utf-8")
    assert seeding.received(mine) == {"release": "0.0.1", "examples": ["one"]}
    assert seeding.started_from(mine)["guidelines"] == {"a"}
    record.unlink()
    record.mkdir()
    assert seeding.received(mine) == {}
    seeding.keep_current(mine)  # cannot write its record: the folder is used as it is, and starting does not fail
    record.rmdir()

    # What the release has that was here already is recorded too, so removing it later is not undone.
    done = seeding.bring_up_to_date(mine)
    assert done["guidelines_added"] == [] and done["examples_added"] == []
    assert seeding.received(mine)["guidelines"] == ["c"] and seeding.received(mine)["examples"] == ["two"]
    store = KnowledgeStore(mine)
    store.remove_guideline("c")
    store.delete_example("two")
    again = seeding.bring_up_to_date(mine)
    assert again["guidelines_added"] == [] and again["examples_added"] == []
    assert [g.id for g in KnowledgeStore(mine).list_guidelines()] == ["a"]

    # A file that cannot be replaced leaves no half-written copy beside it.
    blocked = tmp_path / "blocked.yaml"
    blocked.mkdir()
    (blocked / "inside").write_text("x", encoding="utf-8")
    with contextlib.suppress(OSError):
        _atomic_write(blocked, "new")
    assert not (tmp_path / "blocked.yaml.tmp").exists()
