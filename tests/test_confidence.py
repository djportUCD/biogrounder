"""A model's confidence does not tell a right term from a wrong one, so three things do that work instead:
a second, independent look at the terms a text does not name; a report of how confidence did against known
answers; and, for what a newer release adds, a knowledge folder that follows it without losing its owner's
changes. Also here: a request refused for another reason no longer costs a server its structured output."""

from __future__ import annotations

import asyncio
import json

import pytest
from httpx import Response

from biogrounder import config, seeding
from biogrounder.brain import BrainError, make_brain
from biogrounder.config import Settings
from biogrounder.knowledge import KnowledgeStore
from biogrounder.models import Annotation, Example, ExpectedAnnotation, ForbiddenAnnotation
from biogrounder.validation import confidence_report, score_example, summarize

from .conftest import FakeAnthropic
from .test_core import make_engine
from .test_llm import env_keys_only, settings_for  # noqa: F401  (a fixture)
from .test_trial_fixes import _mention


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ the backward check of unnamed terms
SAID = "The boy had a loss of power."
READING = {
    "summary": "s",
    "function": "f",
    "mechanism": "m",
    "why": "w",
    "mentions": [_mention("loss of power", "phenotype", "muscle weakness")],
    "relations": [],
}
CHOICE = {
    "decisions": [
        {"mention_index": 0, "curie": "HP:0001324", "match_type": "exact", "confidence": 0.9, "rationale": "weak"}
    ],
    "notes": "",
}


def _verdict(relation: str, quote: str = "", why: str = "Power here is muscle strength.") -> dict:
    return {"verdicts": [{"curie": "HP:0001324", "relation": relation, "evidence_span": quote, "explanation": why}]}


@pytest.fixture
def checking(knowledge_dir):
    cfg = knowledge_dir / "config.yaml"
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("check_unnamed_terms: false", "check_unnamed_terms: true"),
        encoding="utf-8",
    )
    return knowledge_dir


def _analyze(answers: list[dict], text: str = SAID, reading: dict = READING, prepare=None):
    fake = FakeAnthropic(answers)

    async def go():
        engine = make_engine(fake)
        if prepare:
            prepare(engine)
        res = await engine.analyze(text)
        await engine.aclose()
        return res

    return run(go()), fake


@pytest.mark.usefixtures("missed_listed_only")
def test_a_term_the_text_does_not_name_is_read_back_and_judged_again(checking, fake_services):
    # 'Muscle weakness' is not in the text, so the choice rests on the model alone: it gets a second look.
    res, fake = _analyze([READING, CHOICE, _verdict("exact", "loss of power")])
    term = res.annotations[0]
    assert term.text_support == "mention" and term.backward_check == "exact"
    assert term.confidence == 0.9 and res.status == "auto" and len(res.learned) == 1
    assert len(fake.requests) == 3 and "check" in res.timings
    # The second look is given the term's definition and not the reasoning that chose it.
    asked = json.dumps(fake.requests[2])
    assert "Muscle weakness" in asked and "loss of power" in asked and '"weak"' not in asked

    # A different concept: the model's 0.9 no longer stands, a person is asked to look, and nothing is learned.
    res, _ = _analyze([READING, CHOICE, _verdict("related", why="Power is not strength.")])
    term = res.annotations[0]
    assert term.backward_check == "related" and term.confidence == 0.3 and term.model_confidence == 0.9
    assert res.status == "needs_review" and res.learned == []
    assert any("read back from its definition" in r and "Power is not strength" in r for r in res.review_reasons)

    # More general than the text: recorded as broader, which is not a reason for review (nor learned as exact).
    res, _ = _analyze([READING, CHOICE, _verdict("broader")])
    assert res.annotations[0].match_type == "broader" and res.status == "auto" and res.learned == []

    # Words the check quotes that are not in the text count for nothing.
    res, _ = _analyze([READING, CHOICE, _verdict("exact", "weak legs")])
    assert res.annotations[0].backward_check == "unsupported" and res.status == "needs_review"

    # A verdict is matched to its term however the ID's letters are cased; a term left without one is named.
    lower = _verdict("related")
    lower["verdicts"][0]["curie"] = "hp:0001324"
    res, _ = _analyze([READING, CHOICE, lower])
    assert res.annotations[0].backward_check == "related"
    res, _ = _analyze([READING, CHOICE, {"verdicts": []}])
    assert res.annotations[0].backward_check is None and res.annotations[0].confidence == 0.9
    assert any("gave no verdict for 1 term(s) (HP:0001324)" in n for n in res.notes)


@pytest.mark.usefixtures("missed_listed_only")
def test_a_named_term_is_not_checked_and_a_failed_check_is_said(checking, fake_services):
    named = "The boy had muscle weakness."
    reading = READING | {"mentions": [_mention("muscle weakness", "phenotype", "muscle weakness")]}
    res, fake = _analyze([reading, CHOICE], named, reading)
    assert res.annotations[0].text_support == "label" and res.annotations[0].backward_check is None
    assert len(fake.requests) == 2  # the text names the term: no third call

    def found_by_an_annotator(engine):
        async def annotate(text, fast_only=False, slow_only=False):
            hint = {"text": "loss of power", "curie": "HP:0001324", "label": "Muscle weakness", "source": "bioportal"}
            return {"annotators": ["bioportal"], "hints": [hint] if fast_only else []}

        engine.sources.annotate = annotate

    # A term a fast outside annotator found in the text has support the model did not supply: not checked.
    res, fake = _analyze([READING, CHOICE], prepare=found_by_an_annotator)
    assert res.annotations[0].text_support == "annotator" and res.annotations[0].backward_check is None
    assert len(fake.requests) == 2 and res.status == "auto"

    def down(engine):
        async def check(text, terms):
            raise BrainError("the model is not answering")

        engine.brain.check = check

    res, _ = _analyze([READING, CHOICE], prepare=down)
    assert res.annotations[0].backward_check is None and res.annotations[0].confidence == 0.9
    assert res.status == "auto" and any("backward check" in n and "could not be run" in n for n in res.notes)


def test_without_a_server_side_model_the_calling_ai_is_told_which_terms_to_judge_again(checking, fake_services):
    async def go():
        engine = make_engine(FakeAnthropic([]))
        engine.brain = None
        res = await engine.record_client_analysis(
            text=SAID,
            summary="s",
            function="f",
            mechanism="m",
            why="w",
            relations=[],
            annotations=[{"mention": "loss of power", "kind": "phenotype", "curie": "HP:0001324", "confidence": 0.9}],
        )
        await engine.aclose()
        return res

    res = run(go())
    assert any("not named in the text (HP:0001324)" in n and "check_support" in n for n in res.notes)


# ------------------------------------------------------------------ did confidence tell right from wrong?
def _picks(right: list[float], wrong: list[float], **more) -> list[dict]:
    return [{"confidence": c, "judged": "right", **more} for c in right] + [
        {"confidence": c, "judged": "wrong", **more} for c in wrong
    ]


def test_the_confidence_report_says_whether_confidence_separated_right_from_wrong():
    few = confidence_report(_picks([0.9, 0.8], [0.85]), 0.6)
    assert few["separation"] == 0.5 and few["reading"].startswith("Too few judged terms (2 right, 1 wrong)")

    # Right and wrong terms with the same spread of confidence: a coin toss, and the report says so.
    same = [0.6, 0.65, 0.7, 0.75, 0.8, 0.85, 0.9, 0.92, 0.95, 0.99]
    flat = confidence_report([*_picks(same, same), {"confidence": 0.5, "judged": None}], 0.6)
    assert flat["separation"] == 0.5 and "did not separate" in flat["reading"]
    assert flat["judged"] == 20 and flat["not_judged"] == 1
    assert flat["at_or_above_threshold"] == {"right": 10, "wrong": 10, "share_right": 0.5}
    assert flat["below_threshold"] == {"right": 0, "wrong": 0, "share_right": None}

    good = confidence_report(_picks(same, [c - 0.5 for c in same]), 0.6)
    assert good["separation"] == 1.0 and "usually had the higher confidence" in good["reading"]
    assert good["below_threshold"]["wrong"] == 10 and good["bands"][0] == {
        "from": 0.0,
        "to": 0.4,
        "right": 0,
        "wrong": 6,
        "share_right": 0.0,
    }

    # A failed backward check lowers the confidence a run reports; the model's own is what is judged here,
    # and what the check made of it is given beside it.
    checked = _picks(same, []) + [
        {"confidence": c, "confidence_after_check": 0.3, "judged": "wrong", "backward_check": "related"} for c in same
    ]
    both = confidence_report(checked, 0.6)
    assert both["separation"] == 0.5 and both["after_check"]["separation"] == 1.0
    assert both["after_check"]["at_or_above_threshold"] == {"right": 10, "wrong": 0, "share_right": 1.0}
    assert "after_check" not in flat  # nothing was lowered there

    # The signals that are not the model's opinion of itself are split the same way.
    mixed = confidence_report(
        _picks([0.9], [], text_support="label") + _picks([], [0.9], text_support="mention", backward_check="related"),
        0.6,
    )
    assert mixed["by_text_support"] == {
        "label": {"right": 1, "wrong": 0, "share_right": 1.0},
        "mention": {"right": 0, "wrong": 1, "share_right": 0.0},
    }
    assert set(mixed["by_backward_check"]) == {"not checked", "related"}


def test_scoring_an_example_says_which_chosen_terms_it_can_judge():
    example = Example(
        id="e",
        title="t",
        text="x",
        annotations=[ExpectedAnnotation(mention="weak", curie="HP:0001324")],
        forbidden=[ForbiddenAnnotation(curie="MONDO:0000001", reason="not a disease of the text")],
    )
    chosen = [
        Annotation(mention="weak", kind="phenotype", curie="HP:0001324", confidence=0.7, text_support="mention"),
        Annotation(mention="ill", kind="disease", curie="MONDO:0000001", confidence=0.95, text_support="label"),
        Annotation(mention="boy", kind="other", curie="UBERON:0000001", confidence=0.8),
    ]
    row = score_example(example, chosen)
    assert [(p["curie"], p["judged"]) for p in row["picks"]] == [
        ("HP:0001324", "right"),
        ("MONDO:0000001", "wrong"),
        ("UBERON:0000001", None),  # examples list the key terms, not every one: an extra term is not judged
    ]
    report = summarize([row], threshold=0.6)["confidence"]
    assert report["judged"] == 2 and report["not_judged"] == 1 and report["separation"] == 0.0
    assert "confidence" not in summarize([row])

    # An expected term is right, also when another phrase the example forbids was given the same ID
    # (that is counted against the answer as a forbidden phrase, not against the term).
    example.forbidden = [ForbiddenAnnotation(mention="feeble", reason="too vague to ground")]
    chosen[0].other_mentions = ["feeble"]
    chosen[0].model_confidence, chosen[0].confidence = 0.7, 0.3  # lowered by a failed backward check
    row = score_example(example, chosen[:1])
    assert row["forbidden_found"] and row["picks"][0]["judged"] == "right"
    assert row["picks"][0]["confidence"] == 0.7 and row["picks"][0]["confidence_after_check"] == 0.3


# ------------------------------------------------------------------ a refusal for another reason
class Server:
    """An OpenAI-compatible server that refuses some requests."""

    def __init__(self, refuse, answer: dict | None = None):
        self.refuse, self.answer, self.forms = refuse, answer, []

    def chat(self, request):
        body = json.loads(request.content)
        form = (body.get("response_format") or {}).get("type", "prompt")
        self.forms.append(form)
        if self.refuse(form):
            return Response(400, json={"error": {"message": self.refuse(form)}})
        message = {"role": "assistant", "content": json.dumps(self.answer)}
        return Response(200, json={"model": "m", "choices": [{"finish_reason": "stop", "message": message}]})


@pytest.mark.usefixtures("env_keys_only")
def test_a_request_refused_in_every_form_does_not_cost_the_server_its_structured_output(
    knowledge_dir, fake_services, monkeypatch
):
    def hosted() -> Settings:
        return settings_for(
            monkeypatch, "openai-compatible", BIOGROUNDER_LLM_URL="http://llm.test/v1", BIOGROUNDER_MODEL="m"
        )

    async def read(server, brain=None, times: int = 1):
        fake_services.post("http://llm.test/v1/chat/completions").mock(side_effect=server.chat)
        brain = brain or make_brain(hosted())
        try:
            for _ in range(times):
                await brain.read("Some text.", [], [], [])
        finally:
            await brain.aclose()
        return brain

    # Too long a text is refused however the output is asked for: the next request starts from a schema again.
    too_long = Server(lambda form: "This model's maximum context length is 8192 tokens.")
    brain = make_brain(hosted())
    with pytest.raises(BrainError, match="maximum context length"):
        run(read(too_long, brain))
    assert too_long.forms == ["json_schema", "json_object", "prompt"] and brain.mode == "json_schema"

    # A server that does not take a JSON schema is asked the simpler way, and that is remembered.
    plain = Server(lambda form: "json_schema is not supported" if form == "json_schema" else "", READING)
    brain = run(read(plain, times=2))
    assert plain.forms == ["json_schema", "json_object", "json_object"] and brain.mode == "json_object"


# ------------------------------------------------------------------ what a folder gets from a newer release
def _folder(path, rules: dict[str, str], examples=(), sources=(), settings: str = "") -> None:
    (path / "examples").mkdir(parents=True, exist_ok=True)
    (path / "guidelines.yaml").write_text(
        "# rules\nguidelines:\n" + "".join(f"- id: {i}\n  text: {t}\n  kinds: []\n" for i, t in rules.items()),
        encoding="utf-8",
    )
    for e in examples:
        (path / "examples" / f"{e}.yaml").write_text(f"id: {e}\ntitle: {e}\ntext: A text.\n", encoding="utf-8")
    (path / "sources.yaml").write_text(
        "sources:\n" + "".join(f"  - id: {s}\n    adapter: {s}\n" for s in sources), encoding="utf-8"
    )
    (path / "config.yaml").write_text(settings, encoding="utf-8")


OLD = "review_threshold: 0.6\ncode_systems:\n  OMIM: [OMIM]\n  MeSH: [MESH]\ngene_species: human,mouse\n"
NEW = (
    "review_threshold: 0.6\ncode_systems:\n  OMIM: [OMIM, MIM]\n  MeSH: [MESH]\n  Cellosaurus: [Cellosaurus]\n"
    "gene_species: human,mouse,rat\ncheck_unnamed_terms: true\n"
)


def test_a_folder_follows_a_newer_release_without_losing_its_owners_changes(tmp_path, monkeypatch):
    release, mine = tmp_path / "release", tmp_path / "mine"
    _folder(release, {"a": "Rule A.", "b": "Rule B.", "c": "Rule C."}, ["one", "two"], ["ols", "cellosaurus"], NEW)
    # The folder as an earlier release made it, with its record of that ...
    _folder(mine / config.SHIPPED, {"a": "Rule A.", "b": "Rule B."}, ["one"], ["ols"], OLD)
    # ... and as its owner has it now: rule b removed, a rule of their own, and two settings changed.
    _folder(
        mine,
        {"a": "Rule A, as I word it.", "mine": "My rule."},
        ["one"],
        ["ols"],
        OLD.replace("0.6", "0.7").replace("[MESH]", "[MESH, MSH]"),
    )
    monkeypatch.setattr(config, "SEED_KNOWLEDGE", release)

    planned = seeding.bring_up_to_date(mine, dry_run=True)
    assert planned["guidelines_added"] == ["c"] and planned["examples_added"] == ["two"]
    assert planned["sources_followed"] == ["cellosaurus"]
    assert not (mine / config.SHIPPED / seeding.RECEIVED).exists()  # a dry run writes nothing

    done = seeding.bring_up_to_date(mine)
    store = KnowledgeStore(mine)
    assert done["guidelines_added"] == ["c"]
    rules = {g.id: g.text for g in store.list_guidelines()}
    assert rules == {"a": "Rule A, as I word it.", "mine": "My rule.", "c": "Rule C."}  # b stays removed
    assert (mine / "guidelines.yaml").read_text(encoding="utf-8").startswith("# rules\n")  # the file's own text is kept
    assert {e.id for e in store.list_examples()} == {"one", "two"}
    assert [s["id"] for s in store.list_sources_raw()] == ["ols", "cellosaurus"]
    cfg = store.config
    assert cfg["review_threshold"] == 0.7  # changed by the owner: theirs
    assert cfg["gene_species"] == "human,mouse,rat"  # never touched: follows the release
    assert cfg["check_unnamed_terms"] is True  # new in the release
    assert cfg["code_systems"] == {"OMIM": ["OMIM", "MIM"], "MeSH": ["MESH", "MSH"], "Cellosaurus": ["Cellosaurus"]}

    # Bringing the same rules twice (two processes starting at once) adds them once.
    store.append_guidelines(KnowledgeStore(release).list_guidelines())
    assert [g.id for g in store.list_guidelines()] == ["a", "mine", "c", "b"]  # b was not there; c only once
    store.remove_guideline("b")
    # While another process holds the folder, this one leaves the work to it.
    with seeding._only_one(mine) as first, seeding._only_one(mine) as second:
        assert first and not second
        assert "Another process" in seeding.bring_up_to_date(mine)["note"]
    assert not (mine / config.SHIPPED / "updating.lock").exists()
    # A file the rules cannot simply be appended to (another key follows them) is rewritten, not broken.
    odd = tmp_path / "odd"
    _folder(odd, {"x": "Rule X."})
    with (odd / "guidelines.yaml").open("a", encoding="utf-8") as f:
        f.write("notes: mine\n")
    KnowledgeStore(odd).append_guidelines(KnowledgeStore(release).list_guidelines()[:1])
    assert [g.id for g in KnowledgeStore(odd).list_guidelines()] == ["x", "a"]

    # What a release brought and the owner then removed is not brought again.
    store.remove_guideline("c")
    store.delete_example("two")
    again = seeding.bring_up_to_date(mine)
    assert again["guidelines_added"] == [] and again["examples_added"] == []
    assert seeding.received(mine)["guidelines"] == ["c"]


def test_only_a_folder_that_follows_releases_is_given_anything(tmp_path, monkeypatch):
    release, custom = tmp_path / "release", tmp_path / "custom"
    # 'prefer-mondo', 'lep-ob-mouse' and 'mygene' were in release 0.2.0; 'a', 'one' and 'cellosaurus' are newer.
    _folder(
        release,
        {"a": "Rule A.", "prefer-mondo": "Prefer MONDO."},
        ["one", "lep-ob-mouse"],
        ["ols", "mygene", "cellosaurus"],
        NEW,
    )
    _folder(custom, {"mine": "My rule."}, [], ["ols"], "review_threshold: 0.6\n")
    with (custom / "sources.yaml").open("a", encoding="utf-8") as f:
        f.write("  - just a word\n")  # not an entry: passed over, and the folder still gets the rest
    monkeypatch.setattr(config, "SEED_KNOWLEDGE", release)

    # A folder of someone's own making is left exactly as it is ...
    assert not seeding.follows(custom)
    store = KnowledgeStore(custom)
    assert [s["id"] for s in store.list_sources_raw()] == ["ols"] and "check_unnamed_terms" not in (
        seeding.settings_for(custom, {"review_threshold": 0.6})
    )
    # ... until its owner asks; from then on it follows. With no record of what it started from, it is
    # compared with release 0.2.0: what that release had and this folder lacks was removed by its owner,
    # and only what is newer arrives.
    done = seeding.bring_up_to_date(custom)
    assert done["compared_with"] == "release 0.2.0" and "no record of what it started from" in done["note"]
    assert done["guidelines_added"] == ["a"] and done["examples_added"] == ["one"]
    assert done["sources_followed"] == ["cellosaurus"]
    assert seeding.follows(custom)
    store = KnowledgeStore(custom)
    assert [g.id for g in store.list_guidelines()] == ["mine", "a"]
    assert [s["id"] for s in store.list_sources_raw()] == ["ols", "cellosaurus"]

    # The folder the package seeded follows from the start; release 0.2.0 kept no record, and that is allowed for.
    home = tmp_path / "home"
    _folder(home, {"gene-species": "The old rule."}, ["lep-ob-mouse"], ["ols", "mygene"], "review_threshold: 0.6\n")
    monkeypatch.setattr(config, "USER_KNOWLEDGE", home)
    assert seeding.follows(home)
    seeding.keep_current(home)
    assert [g.id for g in KnowledgeStore(home).list_guidelines()] == ["gene-species", "a"]
    assert {e.id for e in KnowledgeStore(home).list_examples()} == {"lep-ob-mouse", "one"}
    assert seeding.received(home)["release"]
    seeding.keep_current(home)  # once per release: a second start changes nothing
    assert [g.id for g in KnowledgeStore(home).list_guidelines()] == ["gene-species", "a"]

    # The release's own folder has nothing to take from itself.
    assert "nothing to add" in seeding.bring_up_to_date(release)["note"]
