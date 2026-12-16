"""Fixes that came out of a second 20-text trial (8 December 2026, release 0.3.2, a slow hosted model): a
phrase said across a list flagged as not in the text, a cell line's metastatic site read as its tissue, a slow
model reported as unreachable, a backward check with no time limit of its own, a shorter-form hit the command
line did not mark, and a gene left ungrounded for a species that is not searched."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import re
import time

import httpx
import pytest
from httpx import Response

from biogrounder import pipeline
from biogrounder.api import create_app
from biogrounder.brain import BrainError, BrainTimeout, make_brain
from biogrounder.cli import main as cli_main
from biogrounder.config import Settings
from biogrounder.models import Reading
from biogrounder.pipeline import Engine, _species_notes
from biogrounder.validation import across_a_list, in_text, text_support

from .conftest import FakeAnthropic
from .test_confidence import CHOICE, READING, _analyze, _mention, checking  # noqa: F401  (a fixture)
from .test_core import make_engine
from .test_llm import env_keys_only, settings_for  # noqa: F401  (a fixture)
from .test_scan_and_merge import Queue
from .test_trial_fixes import A549, HEPATOCYTE, _ann
from .test_trial_fixes import CHOICE as TRIAL_CHOICE
from .test_trial_fixes import READING as TRIAL_READING
from .test_trial_fixes import TEXT as TRIAL_TEXT


@contextlib.contextmanager
def stops_with(match: str):
    """The command line stops with the code for bad input, and says why on standard error."""
    said = io.StringIO()
    with pytest.raises(SystemExit) as stop, contextlib.redirect_stderr(said):
        yield
    assert stop.value.code == 2 and re.search(match, said.getvalue())


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ a phrase said across a list
TH17 = "The assay measures Th17 differentiation and response in human peripheral blood."


@pytest.mark.parametrize(
    ("text", "phrase", "said"),
    [
        (TH17, "Th17 response", True),  # the first word is shared
        (TH17, "Th17 blood", False),  # 'in human peripheral' is not a list
        ("Signs of ocular and auditory toxicity were seen.", "ocular toxicity", True),  # the last word is shared
        ("Liver, kidney and lung weights were recorded.", "liver weight", True),
        ("Liver, kidney and lung weights were recorded.", "kidney weight", True),
        ("Th17 differentiation, response and survival were measured.", "Th17 response", True),
        ("TGF-β production and/or secretion rose.", "TGF-beta secretion", True),
        ("In mice, liver weight fell.", "mice weight", False),  # a comma alone is not a list
        ("Th17 differentiation but not response was seen.", "Th17 response", False),
        ("Neither ocular nor auditory toxicity was seen.", "ocular toxicity", False),
        ("Th17 differentiation. And response was seen.", "Th17 response", False),  # two sentences
        ("Mice and rats were given toxicity tests.", "mice toxicity", False),  # a verb stands between
        ("Mice and rats were used.", "mice rats", False),  # nothing but the 'and' between
        (TH17, "response", False),  # one word is either in the text or not
        ("Th17 differentiation, survival, and response were measured.", "Th17 response", True),  # a list of three
        ("Th17 cells proliferated, and response to IL-23 was lost.", "Th17 response", False),  # a new clause
        ("In diabetic mice, kidney weight and function were reduced.", "diabetic kidney", False),
        ("Normal growth and developmental delay were noted.", "growth delay", False),  # the growth was normal
        ("The patient had no hearing or vision loss.", "hearing loss", False),
    ],
)
def test_words_shared_across_a_list_count_for_each_item(text, phrase, said):
    assert across_a_list(text, phrase) is said


def test_a_long_text_without_sentences_is_still_read_quickly():
    import time

    started = time.perf_counter()
    assert not across_a_list("a x b x " * 7500, "a b")  # 60,000 characters, the most the API accepts
    assert not across_a_list("cell x death y " * 4000, "cell death")
    assert time.perf_counter() - started < 5  # it took minutes when every pair of places was tried


def test_a_phrase_said_across_a_list_is_supported_but_is_not_the_texts_wording():
    label = "T-helper 17 type immune response"
    assert text_support(TH17, label, [], "", False, mention="Th17 response") == "mention"
    assert text_support(TH17, label, [], "", False, mention="Th1 response") == "none"
    assert not in_text(TH17, "Th17 response")  # word for word it is not there


def test_a_phrase_said_across_a_list_is_not_flagged_and_not_learned(knowledge_dir, fake_services):
    def record(text: str):
        async def go():
            engine = Engine(Settings())
            res = await engine.record_client_analysis(
                text,
                "s",
                "f",
                "m",
                "w",
                [],
                [{"mention": "loss of power", "kind": "phenotype", "curie": "HP:0001324", "confidence": 0.95}],
            )
            await engine.aclose()
            return res

        return run(go())

    across = record("The boy had a loss of grip and power.")
    assert across.annotations[0].text_support == "mention"
    assert not any("contains neither these words" in r for r in across.review_reasons)
    assert across.learned == []  # 'loss of power' is not what the text says word for word
    assert record("The boy had a loss of power.").learned  # the same phrase, as written, is learned
    assert record("The boy lost his grip.").annotations[0].text_support == "none"


# ------------------------------------------------------------------ where a cell line was taken from
BEWO = {
    "accession-list": [{"type": "primary", "value": "CVCL_LB83"}],
    "name-list": [{"type": "identifier", "value": "BeWo b30"}],
    "category": "Cancer cell line",
    "derived-from-site-list": [
        {
            "site": {
                "site-type": "Metastatic",
                "value": "Fetal brain",
                "xref-list": [{"iri": "http://purl.obolibrary.org/obo/UBERON_0006238", "label": "future brain"}],
            }
        }
    ],
}


def test_a_metastatic_site_is_said_to_be_one(knowledge_dir, fake_services):
    lung_site = A549["derived-from-site-list"][0]["site"] | {"site-type": "In situ"}
    in_situ = A549 | {"derived-from-site-list": [{"site": lung_site}]}
    records = {"CVCL_LB83": BEWO, "CVCL_0023": in_situ, "CVCL_0001": A549}

    def record(request):
        cl = records.get(request.url.path.rsplit("/", 1)[-1])
        return Response(200, json={"Cellosaurus": {"cell-line-list": [cl]}}) if cl else Response(404, json={})

    fake_services.get(url__regex=r"https://api\.cellosaurus\.org/cell-line/.*").mock(side_effect=record)

    async def go():
        engine = Engine(Settings())
        found = [await engine.resolve(f"Cellosaurus:{ac}") for ac in records]
        await engine.aclose()
        return found

    bewo, a549, untyped = run(go())
    # BeWo is a placental line grown from a metastasis in the brain: 'derived from: future brain' misread it.
    assert "derived from: Fetal brain (metastatic site)" in bewo.definition
    [site] = [r for r in bewo.related if r["relation"] == "derived from"]
    assert site == {
        "relation": "derived from",
        "id": "UBERON:0006238",
        "label": "future brain",
        "source": "cellosaurus",
        "site": "Fetal brain",
        "site_type": "Metastatic",
    }
    assert "derived from: Lung;" in a549.definition and "metastatic" not in a549.definition
    [lung] = [r for r in a549.related if r["relation"] == "derived from"]
    assert lung["site_type"] == "In situ" and lung["site"] == "Lung"
    # A record that gives no site type says nothing about it.
    assert "site_type" not in next(r for r in untyped.related if r["relation"] == "derived from")


# ------------------------------------------------------------------ a slow model
def _slow_model(monkeypatch, **env) -> Settings:
    return settings_for(
        monkeypatch, "openai-compatible", BIOGROUNDER_LLM_URL="http://llm.test/v1", BIOGROUNDER_MODEL="slow", **env
    )


@pytest.mark.usefixtures("env_keys_only")
def test_a_model_that_ran_out_of_time_is_not_called_unreachable(knowledge_dir, fake_services, monkeypatch):
    chat = fake_services.post("http://llm.test/v1/chat/completions")

    def ask(settings: Settings, failure: Exception) -> BrainError:
        chat.mock(side_effect=failure)

        async def go():
            brain = make_brain(settings)
            try:
                with pytest.raises(BrainError) as caught:
                    await brain._chat("system", [{"role": "user", "content": "text"}], Reading)
                return brain, caught.value
            finally:
                await brain.aclose()

        return run(go())

    brain, slow = ask(_slow_model(monkeypatch), httpx.ReadTimeout("slow"))
    assert isinstance(slow, BrainTimeout) and brain.timeout == 300
    assert "did not answer within 300 s" in str(slow) and "BIOGROUNDER_LLM_TIMEOUT" in str(slow)
    assert "Could not reach" not in str(slow)

    brain, slow = ask(_slow_model(monkeypatch, BIOGROUNDER_LLM_TIMEOUT="45"), httpx.ReadTimeout("slow"))
    assert brain.timeout == 45 and brain.client.timeout.read == 45 and "within 45 s" in str(slow)

    # A server that cannot be reached at all is still said to be that.
    for failure in (httpx.ConnectError("refused"), httpx.ConnectTimeout("no route")):
        _, down = ask(_slow_model(monkeypatch), failure)
        assert not isinstance(down, BrainTimeout) and "Could not reach" in str(down)
    # A gateway that gives up first cuts the connection: reached, and not answered.
    _, cut = ask(_slow_model(monkeypatch), httpx.RemoteProtocolError("Server disconnected"))
    assert "closed the connection without answering" in str(cut) and "Could not reach" not in str(cut)

    # 0 means no limit, as it does for the backward check; a value that is not a number is named.
    brain, slow = ask(_slow_model(monkeypatch, BIOGROUNDER_LLM_TIMEOUT="0"), httpx.ReadTimeout("slow"))
    assert brain.timeout is None and brain.client.timeout.read is None and "did not answer in time" in str(slow)
    with pytest.raises(BrainError, match="BIOGROUNDER_LLM_TIMEOUT must be a number of seconds, not '300s'"):
        make_brain(_slow_model(monkeypatch, BIOGROUNDER_LLM_TIMEOUT="300s"))
    Settings()  # and it does not stop a command that needs no model


def _limit(knowledge_dir, seconds: str) -> None:
    cfg = knowledge_dir / "config.yaml"
    text = cfg.read_text(encoding="utf-8")
    assert "check_timeout_seconds: 0\n" in text
    cfg.write_text(text.replace("check_timeout_seconds: 0\n", f"check_timeout_seconds: {seconds}\n"), encoding="utf-8")


def test_the_backward_check_can_have_a_time_limit_of_its_own(checking, fake_services):  # noqa: F811
    def slow(engine):
        async def check(text, terms):
            await asyncio.sleep(30)

        engine.brain.check = check

    def timed_out(engine):
        async def check(text, terms):
            raise BrainTimeout("the model did not answer within 300 s")

        engine.brain.check = check

    _limit(checking, "0.05")
    res, _ = _analyze([READING, CHOICE], prepare=slow)
    # The answer stands as the model gave it, and the run says the second look did not happen and why.
    assert res.annotations[0].backward_check is None and res.annotations[0].confidence == 0.9
    assert any(
        "could not be run (the model did not answer within 0.05 s, check_timeout_seconds" in n for n in res.notes
    )
    res, _ = _analyze([READING, CHOICE], prepare=timed_out)
    assert any("could not be run (the model did not answer within its time limit)" in n for n in res.notes)

    cfg = checking / "config.yaml"
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("check_timeout_seconds: 0.05", "check_timeout_seconds: soon"),
        encoding="utf-8",
    )
    verdict = {"verdicts": [{"curie": "HP:0001324", "relation": "exact", "evidence_span": "", "explanation": "ok"}]}
    for not_seconds in ("soon", "true"):  # neither is a number of seconds: no limit
        cfg.write_text(cfg.read_text(encoding="utf-8").replace("soon", not_seconds), encoding="utf-8")
        res, _ = _analyze([READING, CHOICE, verdict])
        assert res.annotations[0].backward_check == "exact"


@pytest.mark.usefixtures("missed_listed_only")
def test_the_backward_check_may_quote_a_phrase_said_across_a_list(checking, fake_services):  # noqa: F811
    text = "The boy had a loss of grip and power."

    def verdict(quote: str) -> dict:
        return {"verdicts": [{"curie": "HP:0001324", "relation": "exact", "evidence_span": quote, "explanation": "x"}]}

    for quote in ("loss of grip and power", "loss of power"):  # as the text writes it, or the item alone
        res, _ = _analyze([READING, CHOICE, verdict(quote)], text)
        assert res.annotations[0].backward_check == "exact" and res.status == "auto"
    res, _ = _analyze([READING, CHOICE, verdict("loss of strength")], text)
    assert res.annotations[0].backward_check == "unsupported"  # words that are not there still count for nothing


# ------------------------------------------------------------------ a gene left without an ID
def test_a_gene_left_ungrounded_for_a_species_that_is_not_searched_says_so():
    rat = _ann("rat", "NCBITaxon:10116", "label", kind="organism", label="Rattus norvegicus")
    mouse = _ann("mice", "NCBITaxon:10090", "label", kind="organism", label="Mus musculus")
    bsep = _ann("Bsep", None, "none", kind="gene")
    [note] = _species_notes([bsep, rat], "human,mouse")
    assert note.startswith("'Bsep' was left without an ID") and "Rattus norvegicus" in note and "gene_species" in note
    assert _species_notes([bsep, mouse], "human,mouse") == []  # the text's species is searched: another reason
    assert _species_notes([bsep, rat], "human,mouse,rat") == []
    assert _species_notes([_ann("hepatocyte", None, "none", kind="cell_type"), rat], "human,mouse") == []


# ------------------------------------------------------------------ the command line
def test_the_command_line_shows_that_a_hit_came_from_a_shorter_phrase(knowledge_dir, fake_services, capsys):
    cli_main(["ground", "progressive muscle weakness", "--kind", "phenotype"])
    [hit] = json.loads(capsys.readouterr().out)
    assert hit["curie"] == "HP:0001324" and hit["matched_as"] == "muscle weakness"
    cli_main(["ground", "muscle weakness", "--kind", "phenotype"])
    assert all("matched_as" not in c for c in json.loads(capsys.readouterr().out))


# ------------------------------------------------------------------ a saved run takes in its scan later
def test_a_saved_run_takes_in_its_finished_scan_without_the_model(knowledge_dir, fake_services, monkeypatch):
    from . import conftest

    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)
    monkeypatch.setattr(pipeline, "COLLECT_SECONDS", 0.3)
    cfg = knowledge_dir / "config.yaml"
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("scan_wait_seconds: 120", "scan_wait_seconds: 0.2"), encoding="utf-8"
    )
    queue = Queue(fake_services, ready=False)
    fake = FakeAnthropic([TRIAL_READING, TRIAL_CHOICE])  # two answers: a third question would find none

    async def go():
        engine = make_engine(fake)
        first = await engine.analyze(TRIAL_TEXT)
        early = await engine.complete_run(first.run_id, wait_seconds=0)
        unchanged = engine.store.get_run(first.run_id)
        queue.ready = True
        await asyncio.sleep(1.5)  # the job collects its result with nobody waiting
        done = await engine.complete_run(first.run_id, wait_seconds=0)
        again = await engine.complete_run(first.run_id, wait_seconds=0)
        await engine.aclose()
        later = Engine(Settings())  # another process: the kept result is enough, and no model is set up
        elsewhere = await later.complete_run(first.run_id)
        saved = later.store.get_run(first.run_id)
        await later.aclose()
        return first, early, unchanged, done, again, elsewhere, saved

    first, early, unchanged, done, again, elsewhere, saved = run(go())
    assert any(n.startswith("slow text scan: had not answered") for n in first.notes)
    # Still running: the run is left as it was, and the answer says to ask again.
    assert early["scan"] == "running" and "Ask again" in early["next"] and unchanged == first
    # Finished: what the scan found is in the run, and the note that it was missing is replaced.
    assert done["scan"] == "complete" and done["hints_added"] == 1 and done["annotators"] == ["pubtator_text"]
    assert [h["curie"] for h in done["possibly_missed"]] == ["NCBIGene:1756"]  # found by the scan, not chosen
    assert [h["curie"] for h in saved.outside_annotations] == ["NCBIGene:1756"] and saved.possibly_missed
    assert [n for n in saved.notes if n.startswith("slow text scan")] == [
        "slow text scan: taken in after the analysis (pubtator_text)"
    ]
    # Asked twice, or from another process, nothing more changes; the choices are the model's, untouched.
    assert again["hints_added"] == 0 and elsewhere["hints_added"] == 0 and elsewhere["scan"] == "complete"
    assert [(a.curie, a.confidence) for a in saved.annotations] == [(a.curie, a.confidence) for a in first.annotations]
    assert queue.submitted == [TRIAL_TEXT] and len(fake.requests) == 2  # queued once; the model asked no more


@pytest.mark.usefixtures("missed_listed_only")
def test_a_term_the_scan_found_is_supported_and_one_it_alone_found_is_listed(checking, fake_services):  # noqa: F811
    found = [
        {"text": "weak legs", "curie": "HP:0001324", "label": "Muscle weakness", "source": "pubtator_text"},
        {"text": "weak legs", "curie": "HP:0003701", "label": "Proximal muscle weakness", "source": "pubtator_text"},
    ]

    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(
            "The boy had weak legs.",
            "s",
            "f",
            "m",
            "w",
            [],
            [{"mention": "loss of power", "kind": "phenotype", "curie": "HP:0001324", "confidence": 0.95}],
        )
        answers = [{"annotators": ["pubtator_text"], "hints": [], "warnings": ["pubtator_text: ReadTimeout"]}]
        meanwhile = []

        async def annotate(text, fast_only=False, slow_only=False):
            if fast_only:
                return {"annotators": [], "hints": []}
            for change in meanwhile:
                change()
            return answers.pop(0) if answers else {"annotators": ["pubtator_text"], "hints": found}

        engine.sources.annotate = annotate
        failed = await engine.complete_run(res.run_id)
        after_failure = engine.store.get_run(res.run_id)
        done = await engine.complete_run(res.run_id)
        saved = engine.store.get_run(res.run_id)

        # While a later call waits for the annotators, a person confirms the run: that is not written over.
        def confirmed():
            now = engine.store.get_run(res.run_id)
            now.status, now.summary = "reviewed", "seen by a person"
            engine.store.save_run(now)

        saved.status, saved.outside_annotations = "needs_review", []
        engine.store.save_run(saved)
        meanwhile.append(confirmed)
        during = await engine.complete_run(res.run_id)
        kept = engine.store.get_run(res.run_id)
        meanwhile.clear()
        assert during["status"] == "reviewed" and kept.status == "reviewed" and kept.summary == "seen by a person"
        assert len(kept.outside_annotations) == 2

        saved.status = "reviewed"  # a person has been through it since
        saved.outside_annotations, saved.possibly_missed = [], []
        engine.store.save_run(saved)
        reviewed = await engine.complete_run(res.run_id)

        engine.sources.annotators_active = lambda: False
        none = await engine.complete_run(res.run_id)
        with pytest.raises(KeyError, match="no run 'no-such-run'"):
            await engine.complete_run("no-such-run")
        await engine.aclose()
        return res, failed, after_failure, done, saved, reviewed, none

    res, failed, after_failure, done, saved, reviewed, none = run(go())
    assert res.status == "needs_review" and res.annotations[0].text_support == "none"
    # An annotator that failed is said to have failed, and the run still waits for it.
    assert failed["scan"] == "incomplete" and failed["warnings"] == ["pubtator_text: ReadTimeout"]
    assert (
        after_failure.status == "needs_review" and "slow text scan: pubtator_text: ReadTimeout" in after_failure.notes
    )
    # The scan found the chosen term in the text: that is support, and the reason for review is gone.
    assert done["newly_supported"] == [{"mention": "loss of power", "curie": "HP:0001324", "text_support_was": "none"}]
    assert done["status_was"] == "needs_review" and done["status"] == "auto" and done["review_reasons"] == []
    assert [h["curie"] for h in done["possibly_missed"]] == ["HP:0003701"]
    assert not any("ReadTimeout" in n for n in saved.notes)
    # What the recording said of unnamed terms is said as it is now: none is left.
    assert any("chosen term(s) are not named" in n for n in after_failure.notes)
    assert not any("chosen term(s) are not named" in n for n in saved.notes)
    # An ID a person rejected for a phrase of this text is not offered again as possibly missed.
    pipeline._take_in_scan(saved, found, rejected={"HP:0003701"})
    assert saved.possibly_missed == []
    # A person's review is not undone, and with no annotator there is nothing to take in.
    assert reviewed["status"] == "reviewed" and reviewed["hints_added"] == 2
    assert none["scan"] == "no annotator" and none["newly_supported"] == []


def test_completing_a_run_is_offered_over_rest_and_the_command_line(knowledge_dir, fake_services, capsys):
    from fastapi.testclient import TestClient

    Queue(fake_services)
    with TestClient(create_app(Settings())) as client:
        made = client.post(
            "/runs",
            json={
                "text": "DMD is mutated in these boys.",
                "summary": "s",
                "function": "f",
                "mechanism": "m",
                "why": "w",
                "annotations": [{"mention": "boys", "kind": "phenotype", "curie": "HP:0001324", "confidence": 0.9}],
            },
        )
        assert made.status_code == 200, made.text
        rid = made.json()["run_id"]
        done = client.post(f"/runs/{rid}/scan", params={"wait_seconds": 5})
        assert done.status_code == 200 and done.json()["scan"] == "complete"
        assert [h["curie"] for h in done.json()["possibly_missed"]] == ["NCBIGene:1756"]
        assert client.post("/runs/no-such-run/scan").status_code == 404
    cli_main(["complete", rid])
    assert json.loads(capsys.readouterr().out)["hints_added"] == 0
    with stops_with("no run 'no-such-run'"):
        cli_main(["complete", "no-such-run"])


# ------------------------------------------------------------------ many texts in one job
class ManyQueue:
    """PubTator's text queue, answering what was sent: one document for a text sent on its own, and one per
    'id|t|' line for a job of many. Every 'DMD' in a document is tagged as the gene."""

    BASE = r"https://www\.ncbi\.nlm\.nih\.gov/CBBresearch/Lu/Demo/RESTful/"

    def __init__(self, router, ready: bool = True, refuse: int = 0, slow: float = 0, refuse_from: int = 1):
        self.ready, self.refuse, self.slow, self.submitted, self.asked = ready, refuse, slow, [], []
        self.refuse_from = refuse_from  # the first submission that is refused
        router.post(url__regex=self.BASE + r"request\.cgi").mock(side_effect=self.request)
        router.post(url__regex=self.BASE + r"retrieve\.cgi").mock(side_effect=self.retrieve)

    async def request(self, request):
        from urllib.parse import parse_qs

        self.submitted.append(parse_qs(request.content.decode(), keep_blank_values=True)["text"][0])
        number = len(self.submitted)  # before the wait: two submissions that overlap are two jobs
        await asyncio.sleep(self.slow)  # the service takes its time to take a job
        if self.refuse and number >= self.refuse_from:
            return Response(self.refuse, text="no")
        return Response(200, json={"id": f"JOB{number}"})

    def retrieve(self, request):
        from urllib.parse import parse_qs

        session = parse_qs(request.content.decode())["id"][0]
        self.asked.append(session)
        if not self.ready or not session.startswith("JOB"):  # queued still, or a job it does not know
            return Response(400, text="<!DOCTYPE html><html></html>")
        sent = self.submitted[int(session[3:]) - 1]
        nl, tab = chr(10), chr(9)
        docs = [line.split("|t|", 1) for line in sent.split(nl) if "|t|" in line] or [["00000", sent]]
        out = []
        for doc, text in docs:
            out += [f"{doc}|t|{text}", f"{doc}|a|-"]
            start = text.find("DMD")
            while start >= 0:
                out.append(tab.join([doc, str(start), str(start + 3), "DMD", "Gene", "1756"]))
                start = text.find("DMD", start + 1)
            out.append("")
        return Response(200, text=nl.join(out) + nl)


BOYS = "DMD is mutated in these boys."
TWO_LINES = "The first line names no gene." + chr(10) + "On the second line, DMD is named."
NO_GENE = "Nothing here is a gene."


def test_many_texts_wait_once_and_each_is_filed_as_a_single_scan_files_it(knowledge_dir, fake_services):
    queue = ManyQueue(fake_services)
    texts = [BOYS, TWO_LINES, NO_GENE, "  ", BOYS + " "]

    async def go():
        engine = Engine(Settings())
        first = await engine.scan_many(texts)
        again = await engine.scan_many(texts)
        await engine.aclose()
        later = Engine(Settings())  # another process: what was filed is found text by text
        one = await later.scan_text(TWO_LINES, wait_seconds=5)
        other = await later.scan_text(NO_GENE, wait_seconds=5)
        await later.aclose()
        return first, again, one, other

    first, again, one, other = run(go())
    # One job for the three different texts, each a document with its own id, on one line.
    [job] = queue.submitted
    assert job.count("|t|") == 3 and "1|t|" + BOYS in job and "2|t|" + TWO_LINES.replace(chr(10), " ") in job
    assert first["status"] == "done" and first["annotator"] == "pubtator_text"
    assert (first["texts"], first["different_texts"], first["sent"], first["jobs"]) == (5, 3, 3, 1)
    assert [r.get("terms", r["status"]) for r in first["results"]] == [1, 1, 0, "empty text", 1]
    # Asked again, nothing is sent: every text's result is kept.
    assert (again["sent"], again["jobs"], again["kept_already"]) == (0, 0, 3) and again["status"] == "done"
    # A scan of one of the texts finds its own result at once, with positions in that text.
    [hint] = one["hints"]
    assert (
        hint["curie"] == "NCBIGene:1756"
        and hint["start"] == TWO_LINES.index("DMD")
        and hint["end"] == hint["start"] + 3
    )
    assert other["status"] == "done" and other["hints"] == []
    assert len(queue.submitted) == 1 and len(queue.asked) == 1  # the job was asked for once, by all of them
    kept = (knowledge_dir / "runs" / "scans" / "pubtator_text.json").read_text(encoding="utf-8")
    assert "mutated" not in kept and "second line" not in kept  # the rows are kept, not the texts


def test_a_job_of_many_that_is_still_running_is_not_sent_again(knowledge_dir, fake_services, monkeypatch):
    monkeypatch.setattr(pipeline, "COLLECT_SECONDS", 0.3)
    queue = ManyQueue(fake_services, ready=False)

    async def go():
        engine = Engine(Settings())
        early = await engine.scan_many([BOYS, NO_GENE], wait_seconds=0)
        alone = await engine.scan_text(BOYS, wait_seconds=0.2)  # one of its texts, asked for on its own
        queue.ready = True
        await asyncio.sleep(1.0)  # the job collects its result with nobody waiting
        done = await engine.scan_many([BOYS, NO_GENE, TWO_LINES], wait_seconds=5)
        await engine.aclose()
        return early, alone, done

    early, alone, done = run(go())
    assert early["status"] == "running" and "same texts" in early["next"]
    assert alone["status"] == "running"
    # The two texts already out are not sent again: only the new one is, in a job of its own.
    assert len(queue.submitted) == 2 and queue.submitted[1].count("|t|") == 1 and "DMD is named" in queue.submitted[1]
    assert done["status"] == "done" and (done["kept_already"], done["sent"]) == (2, 1)
    assert [r["terms"] for r in done["results"]] == [1, 0, 1]


def test_a_job_of_many_is_split_by_size_and_a_refused_one_is_not_sent_text_by_text(knowledge_dir, fake_services):
    src = knowledge_dir / "sources.yaml"
    text = src.read_text(encoding="utf-8")
    assert "batch_characters: 100000" in text
    src.write_text(text.replace("batch_characters: 100000", "batch_characters: 1000"), encoding="utf-8")
    long = [f"Text {i} names DMD. " + "It says no more than that. " * 22 for i in range(3)]  # about 600 characters each

    async def go(texts):
        engine = Engine(Settings())
        res = await engine.scan_many(texts)
        with pytest.raises(ValueError, match="at most 200 texts"):
            await engine.scan_many(["x"] * 201)
        with pytest.raises(ValueError, match="no text given"):
            await engine.scan_many([" ", ""])
        await engine.aclose()
        return res

    queue = ManyQueue(fake_services)
    split = run(go(long))
    assert split["jobs"] == 3 and len(queue.submitted) == 3 and split["status"] == "done"
    refused = ManyQueue(fake_services, refuse=400)
    res = run(go([BOYS, NO_GENE]))
    # One refusal, not one per text; and it is said to have failed, not to be running.
    assert res["status"] == "failed" and res["failed"] == 2 and len(refused.submitted) == 1
    assert all(r["status"] == "failed" and "not sent" in r["why"] and "(400)" in r["why"] for r in res["results"])


def test_an_analysis_can_leave_the_slow_scan_to_a_step_of_its_own(knowledge_dir, fake_services, monkeypatch):
    from . import conftest

    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)
    cfg = knowledge_dir / "config.yaml"
    text = cfg.read_text(encoding="utf-8")
    assert "scan_in_analysis: true" in text
    cfg.write_text(text.replace("scan_in_analysis: true", "scan_in_analysis: false"), encoding="utf-8")
    queue = ManyQueue(fake_services)
    with_gene = TRIAL_TEXT + " DMD was not tested."
    fake = FakeAnthropic([TRIAL_READING, TRIAL_CHOICE, TRIAL_READING, TRIAL_CHOICE])

    async def go():
        engine = make_engine(fake)
        first = await engine.analyze(with_gene)
        nothing_sent = list(queue.submitted)
        scanned = await engine.scan_many([with_gene, BOYS])
        done = await engine.complete_run(first.run_id)
        second = await engine.analyze(with_gene)
        await engine.aclose()
        return first, nothing_sent, scanned, done, second

    first, nothing_sent, scanned, done, second = run(go())
    # The analysis queued nothing and waited for nothing, and says how the scan is done instead.
    assert nothing_sent == [] and first.outside_annotations == [] and first.timings["scan_wait"] < 1
    assert any(
        "slow text scan: pubtator_text: this text has no kept scan" in n and "scan-many" in n for n in first.notes
    )
    # Scanned in one job with another text; then the run takes it in, and a new analysis finds it kept.
    assert scanned["status"] == "done" and len(queue.submitted) == 1
    assert done["scan"] == "complete" and [h["curie"] for h in done["possibly_missed"]] == ["NCBIGene:1756"]
    assert [h["curie"] for h in second.outside_annotations] == ["NCBIGene:1756"]
    assert not any(n.startswith("slow text scan") for n in second.notes) and len(queue.submitted) == 1


def test_a_text_goes_to_the_queue_on_one_line_so_positions_are_positions_in_it(knowledge_dir, fake_services):
    queue = ManyQueue(fake_services)

    async def go():
        engine = Engine(Settings())
        scan = await engine.scan_text(TWO_LINES, wait_seconds=5)
        await engine.aclose()
        return scan

    scan = run(go())
    # The service counts a line end as several characters: sent as a space, the positions fit the text.
    assert queue.submitted == [TWO_LINES.replace(chr(10), " ")]
    assert [h["start"] for h in scan["hints"]] == [TWO_LINES.index("DMD")]


def test_scanning_many_texts_is_offered_over_rest_and_the_command_line(knowledge_dir, fake_services, capsys, tmp_path):
    from fastapi.testclient import TestClient

    queue = ManyQueue(fake_services)
    with TestClient(create_app(Settings())) as client:
        res = client.post("/sources/scan-many", json={"texts": [BOYS, NO_GENE], "wait_seconds": 5})
        assert res.status_code == 200 and res.json()["status"] == "done" and res.json()["sent"] == 2
        assert client.post("/sources/scan-many", json={"texts": []}).status_code == 422
        assert client.post("/sources/scan-many", json={"texts": ["x"] * 201}).status_code == 422
    (tmp_path / "one.txt").write_text(BOYS, encoding="utf-8")
    (tmp_path / "list.json").write_text(json.dumps([TWO_LINES, {"id": 7, "text": NO_GENE}]), encoding="utf-8")
    cli_main(["scan-many", str(tmp_path / "one.txt"), "--json", str(tmp_path / "list.json")])
    out = json.loads(capsys.readouterr().out)
    assert (out["texts"], out["kept_already"], out["sent"]) == (3, 2, 1) and len(queue.submitted) == 2
    with stops_with("no text given"):
        cli_main(["scan-many"])


def scans_file(knowledge_dir):
    return knowledge_dir / "runs" / "scans" / "pubtator_text.json"


def test_calls_that_overlap_send_a_text_once(knowledge_dir, fake_services):
    queue = ManyQueue(fake_services, slow=0.4)  # long enough for the other callers to arrive meanwhile

    async def go():
        engine = Engine(Settings())
        first = asyncio.create_task(engine.scan_many([BOYS, NO_GENE]))
        await asyncio.sleep(0.1)  # the first job is being sent
        second = asyncio.create_task(engine.scan_many([BOYS, TWO_LINES]))
        alone = asyncio.create_task(engine.scan_text(BOYS, wait_seconds=20))
        out = await asyncio.gather(first, second, alone)
        await engine.aclose()
        return out

    first, second, alone = run(go())
    assert first["status"] == second["status"] == alone["status"] == "done"
    assert len(queue.submitted) == 2 and sum(BOYS in job for job in queue.submitted) == 1
    assert (second["queued_already"], second["sent"]) == (1, 1)  # BOYS was the first call's; only the new text went


def test_texts_queued_alone_long_ago_join_the_job_instead_of_going_out_one_by_one(knowledge_dir, fake_services):
    queue = ManyQueue(fake_services)

    async def go():
        engine = Engine(Settings())
        _, adapter = engine.sources.batch_annotator()
        old = {adapter._key(t, "All"): {"session": "ABANDONED", "at": time.time() - 400} for t in (BOYS, NO_GENE)}
        scans_file(knowledge_dir).parent.mkdir(parents=True, exist_ok=True)
        scans_file(knowledge_dir).write_text(json.dumps(old), encoding="utf-8")
        res = await engine.scan_many([BOYS, NO_GENE, TWO_LINES])
        await engine.aclose()
        return res

    res = run(go())
    [job] = queue.submitted  # one job holds all three; none went out alone
    assert job.count("|t|") == 3 and res["status"] == "done"
    assert (res["sent"], res["queued_already"], res["jobs"]) == (3, 0, 1)


def test_a_job_of_many_the_service_forgot_is_given_up_and_its_texts_sent_again(knowledge_dir, fake_services):
    src = knowledge_dir / "sources.yaml"
    text = src.read_text(encoding="utf-8")
    assert "max_wait_seconds: 240" in text
    src.write_text(text.replace("max_wait_seconds: 240", "max_wait_seconds: 0.6"), encoding="utf-8")
    queue = ManyQueue(fake_services)

    async def go():
        engine = Engine(Settings())
        _, adapter = engine.sources.batch_annotator()
        out = {
            adapter._key(t, "All"): {"session": "FORGOTTEN", "at": time.time() - 1800, "doc": str(i)}
            for i, t in enumerate((BOYS, NO_GENE), 1)
        }
        scans_file(knowledge_dir).parent.mkdir(parents=True, exist_ok=True)
        scans_file(knowledge_dir).write_text(json.dumps(out), encoding="utf-8")
        first = await engine.scan_many([BOYS, NO_GENE])
        second = await engine.scan_many([BOYS, NO_GENE])
        await engine.aclose()
        return first, second

    first, second = run(go())
    assert first["status"] == "failed" and first["sent"] == 0
    assert all("not known to the service any more" in r["why"] for r in first["results"])
    # Forgotten here too, so the next call packs them into one new job.
    assert second["status"] == "done" and (second["sent"], second["jobs"]) == (2, 1) and len(queue.submitted) == 1


def test_an_answer_that_could_not_be_filed_is_still_given_and_kept_text_by_text(
    knowledge_dir, fake_services, monkeypatch
):
    from biogrounder.sources import PubTatorTextAdapter

    # As when the entries were pushed out of the file while the job was out.
    monkeypatch.setattr(PubTatorTextAdapter, "_file_many", lambda self, session, answer: None)
    queue = ManyQueue(fake_services)

    async def go():
        engine = Engine(Settings())
        res = await engine.scan_many([BOYS, NO_GENE, TWO_LINES])
        again = await engine.scan_many([BOYS, NO_GENE, TWO_LINES])
        await engine.aclose()
        return res, again

    res, again = run(go())
    assert res["status"] == "done" and [r["terms"] for r in res["results"]] == [1, 0, 1]
    assert len(queue.submitted) == 1  # the answer was used: no text went out alone
    assert again["kept_already"] == 3 and len(queue.submitted) == 1


def test_results_are_the_last_to_be_forgotten_after_jobs_that_are_out(knowledge_dir, fake_services, monkeypatch):
    from biogrounder.sources import PubTatorTextAdapter

    monkeypatch.setattr(PubTatorTextAdapter, "MOST", 3)
    ManyQueue(fake_services)

    async def go():
        engine = Engine(Settings())
        _, adapter = engine.sources.batch_annotator()
        now = time.time()
        adapter._remember_all({f"kept{i}": {"rows": "", "at": now - 10 + i} for i in range(3)})
        adapter._remember_all({f"out{i}": {"session": "JOB9", "at": now - 100, "doc": str(i)} for i in range(2)})
        left = set(adapter._remembered())
        await engine.aclose()
        return left

    assert run(go()) == {"out0", "out1", "kept2"}  # the jobs that are out stay, though they are the oldest


def test_scan_many_on_the_command_line_refuses_what_is_not_a_text(knowledge_dir, fake_services, capsys, tmp_path):
    queue = ManyQueue(fake_services)
    with stops_with("cannot read"):
        cli_main(["scan-many", str(tmp_path / "missing.txt")])
    (tmp_path / "bad.json").write_text(json.dumps([BOYS, None]), encoding="utf-8")
    with stops_with("item 2 is not a text"):
        cli_main(["scan-many", "--json", str(tmp_path / "bad.json")])
    assert queue.submitted == []
    # A file saved with a byte-order mark is the same text as one without.
    (tmp_path / "plain.txt").write_text(BOYS, encoding="utf-8")
    (tmp_path / "marked.txt").write_text(BOYS, encoding="utf-8-sig")
    cli_main(["scan-many", str(tmp_path / "plain.txt")])
    capsys.readouterr()
    cli_main(["scan-many", str(tmp_path / "marked.txt")])
    out = json.loads(capsys.readouterr().out)
    assert (out["kept_already"], out["sent"]) == (1, 0) and len(queue.submitted) == 1
    # A pattern the shell did not expand (PowerShell, cmd) is expanded by the command.
    (tmp_path / "other.txt").write_text(NO_GENE, encoding="utf-8")
    cli_main(["scan-many", str(tmp_path / "*.txt")])
    out = json.loads(capsys.readouterr().out)
    assert (out["texts"], out["different_texts"], out["sent"]) == (3, 2, 1)
    with stops_with("no file matches"):
        cli_main(["scan-many", str(tmp_path / "*.csv")])


def test_the_front_door_finds_a_kept_scan_and_queues_none_when_the_scan_is_a_step_of_its_own(
    knowledge_dir, fake_services
):
    cfg = knowledge_dir / "config.yaml"
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("scan_in_analysis: true", "scan_in_analysis: false"), encoding="utf-8"
    )
    queue = ManyQueue(fake_services)

    async def go():
        engine = Engine(Settings())
        await engine.scan_many([BOYS])
        known = await engine.what_does_this_refer_to(" " + BOYS + chr(10))  # as a client may pass it
        found = await engine.sources.scan_result(known["outside_scan"]["scan_id"], 5)
        unknown = await engine.what_does_this_refer_to(NO_GENE)
        nothing = await engine.sources.scan_result(unknown["outside_scan"]["scan_id"], 5)
        await engine.aclose()
        return found, nothing

    found, nothing = run(go())
    assert [h["curie"] for h in found["hints"]] == ["NCBIGene:1756"]
    assert nothing["hints"] == [] and any("no kept scan" in w for w in nothing["warnings"])
    assert len(queue.submitted) == 1  # the one job of scan_many: the front door queued nothing


def test_a_text_with_line_ends_is_not_given_what_an_earlier_version_kept_for_it(knowledge_dir, fake_services):
    import hashlib

    queue = ManyQueue(fake_services)

    async def go():
        engine = Engine(Settings())
        _, adapter = engine.sources.batch_annotator()
        before = {}
        for text in (TWO_LINES, BOYS):  # the key as it was before line ends were sent as spaces
            old = hashlib.sha256(f"{adapter.base}|All|{text}".encode()).hexdigest()[:32]
            before[old] = {"rows": "", "at": time.time()}
        scans_file(knowledge_dir).parent.mkdir(parents=True, exist_ok=True)
        scans_file(knowledge_dir).write_text(json.dumps(before), encoding="utf-8")
        res = await engine.scan_many([TWO_LINES, BOYS])
        await engine.aclose()
        return res

    res = run(go())
    # The text on one line keeps its result; the one with a line end is read anew.
    assert (res["kept_already"], res["sent"]) == (1, 1) and "DMD is named" in queue.submitted[0]


def test_a_forgotten_job_of_many_is_given_up_by_a_caller_that_waits_only_briefly(
    knowledge_dir, fake_services, monkeypatch
):
    monkeypatch.setattr(pipeline, "COLLECT_SECONDS", 0.3)  # as the command line: far less than max_wait_seconds
    queue = ManyQueue(fake_services)

    async def go():
        engine = Engine(Settings())
        _, adapter = engine.sources.batch_annotator()
        out = {
            adapter._key(t, "All"): {"session": "FORGOTTEN", "at": time.time() - 1800, "doc": str(i)}
            for i, t in enumerate((BOYS, NO_GENE), 1)
        }
        scans_file(knowledge_dir).parent.mkdir(parents=True, exist_ok=True)
        scans_file(knowledge_dir).write_text(json.dumps(out), encoding="utf-8")
        first = await engine.scan_many([BOYS, NO_GENE], wait_seconds=0)
        await engine.aclose()
        again = Engine(Settings())  # the next run of the command
        second = await again.scan_many([BOYS, NO_GENE], wait_seconds=5)
        await again.aclose()
        return first, second

    first, second = run(go())
    assert first["status"] == "failed" and all("not known to the service" in r["why"] for r in first["results"])
    assert second["status"] == "done" and second["sent"] == 2 and len(queue.submitted) == 1


def test_a_refused_job_is_said_at_once_though_another_is_still_out(knowledge_dir, fake_services, monkeypatch):
    monkeypatch.setattr(pipeline, "COLLECT_SECONDS", 0.3)
    src = knowledge_dir / "sources.yaml"
    text = src.read_text(encoding="utf-8")
    src.write_text(text.replace("batch_characters: 100000", "batch_characters: 1000"), encoding="utf-8")
    long = [f"Text {i} names DMD. " + "It says no more than that. " * 22 for i in range(2)]  # two jobs
    queue = ManyQueue(fake_services, ready=False, refuse=400, refuse_from=2)

    async def go():
        engine = Engine(Settings())
        res = await engine.scan_many(long, wait_seconds=0)
        await engine.aclose()
        return res

    res = run(go())
    assert len(queue.submitted) == 2 and res["status"] == "failed"
    assert [r["status"] for r in res["results"]] == ["waiting", "failed"] and "(400)" in res["results"][1]["why"]


def test_a_text_queued_alone_whose_job_has_finished_is_collected_and_not_sent_again(knowledge_dir, fake_services):
    queue = ManyQueue(fake_services)
    queue.submitted.append(BOYS)  # JOB1: sent by an earlier run of an analysis, finished since, never collected

    async def go():
        engine = Engine(Settings())
        _, adapter = engine.sources.batch_annotator()
        old = {adapter._key(BOYS, "All"): {"session": "JOB1", "at": time.time() - 400}}
        scans_file(knowledge_dir).parent.mkdir(parents=True, exist_ok=True)
        scans_file(knowledge_dir).write_text(json.dumps(old), encoding="utf-8")
        res = await engine.scan_many([BOYS, NO_GENE])
        await engine.aclose()
        return res

    res = run(go())
    assert res["status"] == "done" and [r["terms"] for r in res["results"]] == [1, 0]
    assert len(queue.submitted) == 2 and BOYS not in queue.submitted[1]  # only the new text went out
    assert (res["sent"], res["queued_already"]) == (1, 1)


def test_scan_many_names_the_file_it_could_not_read_as_text(knowledge_dir, fake_services, tmp_path):
    ManyQueue(fake_services)
    (tmp_path / "picture.bin").write_bytes(bytes([255, 254, 0, 200]))
    with stops_with(r"picture\.bin"):
        cli_main(["scan-many", str(tmp_path / "picture.bin")])
    (tmp_path / "broken.json").write_text("[1, 2", encoding="utf-8")
    with stops_with(r"broken\.json"):
        cli_main(["scan-many", "--json", str(tmp_path / "broken.json")])
