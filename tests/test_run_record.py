"""What a script that runs BioGrounder over many texts relies on: a record of one run when it asks for it, what a
saved run was made with, and an exit code that says whether trying again can help."""

from __future__ import annotations

import json

import httpx
import pytest
from httpx import Response

from biogrounder import __version__, cli, record
from biogrounder.brain import PROVIDERS, BrainError, OpenAICompatibleBrain
from biogrounder.config import Settings
from biogrounder.models import Correction
from biogrounder.pipeline import Engine

from .conftest import FakeAnthropic
from .test_core import make_engine, run
from .test_hidden_failures import CHOICE, DOWN, READING, TEXT
from .test_llm import env_keys_only  # noqa: F401  (a fixture)
from .test_trial_fixes import _mention

MYGENE = r"https://mygene\.info/v3/query.*"
OLS_SEARCH = r"https://www\.ebi\.ac\.uk/ols4/api/search.*"
OLS = r"https://www\.ebi\.ac\.uk/ols4/.*"


@pytest.fixture(autouse=True)
def own_folder(knowledge_dir, env_keys_only):  # noqa: F811
    return knowledge_dir


def chat(answers, seen=None):
    """A stand-in for an OpenAI-compatible server: gives the answers in turn (a dict, or a ready response)."""
    answers = list(answers)

    def handler(request):
        if seen is not None:
            seen.append(json.loads(request.content))
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        if isinstance(a, Response):
            return a
        return Response(
            200,
            json={
                "model": "the-checkpoint",
                "choices": [{"message": {"content": json.dumps(a)}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 7},
            },
        )

    return OpenAICompatibleBrain(
        PROVIDERS["openai"],
        "an-alias",
        "http://llm.test/v1",
        "sk-very-secret",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        extra_body={"cache_salt": "private-salt"},
    )


def analyze(brain, keep=True, text=TEXT, **kw):
    async def go():
        settings = Settings()
        settings.record = keep
        engine = Engine(settings)
        engine.brain = brain
        try:
            return await engine.analyze(text, **kw), engine.last_record
        finally:
            await engine.aclose()

    return run(go())


def lines_of(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


# ------------------------------------------------------------------ the record of one run
def test_no_record_is_kept_unless_asked_for(own_folder, fake_services):
    res, path = analyze(chat([READING, CHOICE]), keep=False)
    assert res.run_id and path is None and not (own_folder / "runs" / "records").exists()


def test_a_record_says_what_was_asked_and_answered(own_folder, fake_services):
    res, path = analyze(chat([READING, CHOICE]))
    assert path == own_folder / "runs" / "records" / f"{res.run_id}.jsonl"
    lines = lines_of(path)
    assert lines[0]["step"] == "start" and lines[0]["text"] == TEXT and lines[0]["biogrounder"] == __version__
    assert lines[-1]["step"] == "end" and lines[-1]["outcome"] == "done"

    read, choose = [x for x in lines if x["step"] == "model"]
    assert (read["purpose"], choose["purpose"]) == ("read", "choose")
    assert read["model_asked"] == "an-alias" and read["model_answered"] == "the-checkpoint"
    assert TEXT in read["sent"]["messages"][1]["content"] and json.loads(read["reply"]) == READING
    assert "MONDO:0010679" in choose["sent"]["messages"][1]["content"] and read["seconds"] >= 0

    lookups = [x for x in lines if x["step"] == "lookup"]
    assert {"ols", "monarch", "pubtator", "pubtator_text"} <= {x["source"] for x in lookups}
    found = next(x for x in lookups if x["source"] == "ols" and x["asked"].get("q") == "Duchenne muscular dystrophy")
    assert found["answered"] and found["hits"] >= 1 and found["answer_from"] == "the source"
    [scan] = [x for x in lines if x["step"] == "text_scan"]
    assert scan["answered"] and scan["waited_seconds"] >= 0 and "seconds_since_sent" in scan


def test_a_record_holds_no_keys_or_private_values(own_folder, fake_services, monkeypatch):
    monkeypatch.setenv("BIOPORTAL_API_KEY", "bp-secret")
    monkeypatch.setenv("NCBI_API_KEY", "ncbi-secret")
    rat = {**READING, "mentions": [_mention("rats", "organism", "rat")]}
    none = {"decisions": [{**CHOICE["decisions"][0], "curie": None, "match_type": "none"}]}
    refused = Response(500, text="could not use cache_salt=private-salt")
    with pytest.raises(BrainError):
        analyze(chat([refused]))
    _, path = analyze(chat([rat, none]), text="The rats ate.")
    for one in path.parent.iterdir():
        said = one.read_text(encoding="utf-8")
        for secret in ("sk-very-secret", "private-salt", "bp-secret", "ncbi-secret"):
            assert secret not in said
        assert '"extra_fields": ["cache_salt"]' in said
    assert "private-salt" not in json.dumps(record.asked("/x", {"q": "a", "api_key": "private-salt"}))


def test_a_run_that_fails_leaves_its_record(own_folder, fake_services):
    with pytest.raises(BrainError):
        analyze(chat([READING, httpx.ReadTimeout("slow")]))
    [path] = (own_folder / "runs" / "records").iterdir()
    lines = lines_of(path)
    read, choose = [x for x in lines if x["step"] == "model"]
    assert "reply" in read and "BrainTimeout" in choose["error"] and "reply" not in choose
    assert lines[-1]["outcome"] == "failed" and "did not answer" in lines[-1]["error"]


def test_a_failed_lookup_and_a_remembered_one_are_told_apart(own_folder, fake_services):
    fake_services.get(url__regex=r"https://mydisease\.info/v1/query.*").mock(return_value=DOWN)
    _, path = analyze(chat([READING, CHOICE]))
    failed = [x for x in lines_of(path) if x["step"] == "lookup" and x["source"] == "mydisease"]
    assert failed and all(x["answered"] is False and x["error"] and "hits" not in x for x in failed)
    assert any(x.get("answer_from") == "memory" for x in lines_of(path) if x["step"] == "lookup")


def test_a_record_that_cannot_be_written_does_not_stop_the_run(own_folder, fake_services):
    (own_folder / "runs").mkdir(exist_ok=True)
    (own_folder / "runs" / "records").write_text("a file where the folder should be", encoding="utf-8")
    res, _ = analyze(chat([READING, CHOICE]))
    assert res.annotations[0].curie == "MONDO:0010679"
    assert any("record of this run could not be written" in n for n in res.notes)


def test_claude_is_recorded_too_and_completing_a_run_adds_to_its_record(own_folder, fake_services):
    async def go():
        engine = make_engine(FakeAnthropic([READING, CHOICE]))
        engine.settings.record = True
        res = await engine.analyze(TEXT)
        await engine.complete_run(res.run_id)
        path = engine.last_record
        await engine.aclose()
        return path

    lines = lines_of(run(go()))
    read = next(x for x in lines if x["step"] == "model")
    assert read["model_answered"] == "claude-opus-5-5" and json.loads(read["reply"]) == READING
    assert [x["doing"] for x in lines if x["step"] == "start"] == ["analyze", "complete"]
    assert [x for x in lines if x["step"] == "text_scan"][-1]["outcome"] == "complete"


@pytest.mark.parametrize(
    ("answer", "hits"),
    [
        (None, 0),
        ([1, 2], 2),
        ({"response": {"docs": [1, 2, 3]}}, 3),
        ({"_embedded": {"terms": []}}, 0),
        ({"hits": [{}]}, 1),
        ({"results": [{"entries": [1, 2]}, {"entries": [3]}]}, 3),
        ({"id": "MONDO:1", "name": "x"}, 1),
        ({}, 0),
        ("<xml/>", None),
    ],
)
def test_hits_are_counted_in_each_shape_of_answer(answer, hits):
    assert record.hits_in(answer) == hits


# ------------------------------------------------------------------ what a run was made with
def test_a_run_names_what_made_it_and_only_changed_parts_differ(own_folder, fake_services):
    async def go():
        engine = Engine(Settings())
        engine.brain = chat([READING, CHOICE])
        run_ = await engine.analyze(TEXT.replace("Duchenne muscular dystrophy", "duchenne MD"))
        saved = engine.store.get_run(run_.run_id)
        after_learning = engine.status()
        (own_folder / "guidelines.yaml").write_text(
            "# a comment\nguidelines:\n- id: g\n  text: a new rule\n  kinds: []\n", encoding="utf-8"
        )
        new_rule = engine.store.fingerprint()
        (own_folder / "guidelines.yaml").write_text(
            "# another\n\nguidelines:\n- {id: g, text: a new rule, kinds: []}\n", encoding="utf-8"
        )
        same_rule = engine.store.fingerprint()
        await engine.feedback(None, [Correction(mention="weak muscles", correct_curie="HP:0001324")])
        corrected = engine.store.fingerprint()
        await engine.aclose()
        return saved, after_learning, new_rule, same_rule, corrected

    saved, status, new_rule, same_rule, corrected = run(go())
    assert saved.biogrounder_version == __version__ == status["version"]
    assert set(saved.knowledge_fingerprint) == {"config", "sources", "guidelines", "examples", "dictionary"}
    assert saved.knowledge_fingerprint == status["knowledge_fingerprint"]  # what it learned itself does not count

    def changed(a, b):
        return {k for k in a if a[k] != b[k]}

    assert changed(saved.knowledge_fingerprint, new_rule) == {"guidelines"}
    assert same_rule == new_rule  # comments and layout do not count
    assert changed(same_rule, corrected) == {"dictionary"}


def test_a_run_the_calling_ai_recorded_names_them_too(own_folder, fake_services):
    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(
            text=TEXT, summary="s", function="f", mechanism="m", why="w", relations=[], annotations=[]
        )
        await engine.aclose()
        return res

    res = run(go())
    assert res.biogrounder_version == __version__ and len(res.knowledge_fingerprint) == 5


# ------------------------------------------------------------------ exit codes
def exit_code(monkeypatch, capsys, *argv, brain=None):
    if brain is not None:
        monkeypatch.setattr("biogrounder.pipeline.make_brain", lambda settings: brain)
    code = 0
    try:
        cli.main(list(argv))
    except SystemExit as stop:
        code = stop.code
    return code, capsys.readouterr()


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (httpx.ReadTimeout("slow"), 3),
        (httpx.ConnectError("no route"), 3),
        (Response(503), 3),
        (Response(429), 3),
        (Response(401), 5),
        (Response(404), 5),
        (Response(413), 5),
    ],
)
def test_a_model_failure_says_whether_to_try_again(monkeypatch, capsys, fake_services, answer, code):
    monkeypatch.setattr(OpenAICompatibleBrain, "BUSY_WAITS", (0.0, 0.0))
    got, out = exit_code(monkeypatch, capsys, "analyze", TEXT, brain=chat([answer] * 3))  # a busy one is asked 3 times
    assert got == code and out.err.startswith("error: ") and out.out == ""


def test_no_model_is_a_matter_of_set_up(monkeypatch, capsys, fake_services):
    assert exit_code(monkeypatch, capsys, "analyze", TEXT)[0] == 5
    monkeypatch.setenv("BIOGROUNDER_BRAIN", "openai")
    code, out = exit_code(monkeypatch, capsys, "analyze", TEXT)
    assert code == 5 and "keys set openai" in out.err
    monkeypatch.setenv("BIOGROUNDER_BRAIN", "anthropic")
    code, out = exit_code(monkeypatch, capsys, "analyze", TEXT)
    assert code == 5 and "keys set anthropic" in out.err


def test_bad_input_is_2(monkeypatch, capsys, fake_services):
    assert exit_code(monkeypatch, capsys, "analyze", "   ", brain=chat([]))[0] == 2
    assert exit_code(monkeypatch, capsys, "complete", "no-such-run")[0] == 2
    assert exit_code(monkeypatch, capsys, "export", "no-such-run")[0] == 2
    assert exit_code(monkeypatch, capsys, "no-such-command")[0] == 2


def test_an_answer_with_a_failed_main_search_is_printed_and_exits_4(monkeypatch, capsys, fake_services):
    fake_services.get(url__regex=OLS_SEARCH).mock(return_value=DOWN)
    none = {"decisions": [{**CHOICE["decisions"][0], "curie": None, "match_type": "none"}]}
    for command in ("analyze", "refer"):
        code, out = exit_code(monkeypatch, capsys, command, TEXT, brain=chat([READING, none]))
        answer = json.loads(out.out)
        assert code == 4 and answer["incomplete"] is True and answer["status"] == "needs_review"


def test_a_failed_extra_is_a_note_and_exits_0(monkeypatch, capsys, fake_services):
    fake_services.get(url__regex=r"https://mydisease\.info/v1/query.*").mock(return_value=DOWN)
    code, out = exit_code(monkeypatch, capsys, "analyze", TEXT, "--record", brain=chat([READING, CHOICE]))
    answer = json.loads(out.out)
    assert code == 0 and answer["incomplete"] is False and any("mydisease" in n for n in answer["notes"])
    assert f"{answer['run_id']}.jsonl" in out.err  # where the record is


def test_lookup_commands_tell_an_outage_from_nothing_found(monkeypatch, capsys, fake_services):
    assert exit_code(monkeypatch, capsys, "lookup", "MONDO:0010679")[0] == 0
    assert exit_code(monkeypatch, capsys, "ground", "Duchenne muscular dystrophy")[0] == 0
    fake_services.get(url__regex=OLS).mock(return_value=DOWN)
    fake_services.get(url__regex=OLS_SEARCH).mock(return_value=DOWN)
    fake_services.get(url__regex=r"https://mydisease\.info/v1/query.*").mock(return_value=DOWN)
    for argv in (
        ("ground", "Duchenne muscular dystrophy"),
        ("ask", "mydisease", "Duchenne"),
        ("identify", "OMIM 310200"),
    ):
        code, out = exit_code(monkeypatch, capsys, *argv)
        assert code == 4 and "an outside source failed" in out.err, argv


def test_an_answer_that_is_not_json_is_a_failure_of_the_source(monkeypatch, capsys, fake_services):
    page = Response(200, text="<html>Down for maintenance</html>")
    fake_services.get(url__regex=OLS_SEARCH).mock(return_value=page)
    fake_services.get(url__regex=MYGENE).mock(return_value=page)
    assert exit_code(monkeypatch, capsys, "ground", "Duchenne muscular dystrophy")[0] == 4
    assert exit_code(monkeypatch, capsys, "ground", "Nrf2", "--kind", "gene")[0] == 4


# ------------------------------------------------------------------ the gene search is a main search
def test_mygene_being_down_is_not_no_such_gene(monkeypatch, capsys, fake_services):
    fake_services.get(url__regex=MYGENE).mock(return_value=Response(403))
    gene = {**READING, "mentions": [_mention("Nrf2", "gene", "Nrf2")]}
    none = {"decisions": [{**CHOICE["decisions"][0], "curie": None, "match_type": "none"}]}
    res, _ = analyze(chat([gene, none]), text="Nrf2 was measured.")
    assert res.incomplete and res.status == "needs_review"
    assert any("'Nrf2' in genes failed" in r for r in res.review_reasons)
    assert exit_code(monkeypatch, capsys, "ask", "mygene", "Nrf2", "--kind", "gene")[0] == 4


def test_a_phrase_mygene_cannot_read_is_not_an_outage(monkeypatch, capsys, fake_services):
    fake_services.get(url__regex=MYGENE).mock(return_value=Response(400))  # 'IL-1(beta': not its query language
    code, out = exit_code(monkeypatch, capsys, "ask", "mygene", "IL-1(beta", "--kind", "gene")
    assert code == 0 and json.loads(out.out)["candidates"] == []


# ------------------------------------------------------------------ found in review
def test_a_gene_id_mygene_refuses_is_not_a_gene_that_does_not_exist(monkeypatch, capsys, fake_services):
    route = fake_services.get(url__regex=r"https://mygene\.info/v3/gene/.*")
    route.mock(return_value=Response(400))
    assert exit_code(monkeypatch, capsys, "lookup", "NCBIGene:4780")[0] == 4

    async def go():
        engine = Engine(Settings())
        try:
            res = await engine.record_client_analysis(
                text="NFE2L2 was knocked down.",
                summary="s",
                function="f",
                mechanism="m",
                why="w",
                relations=[],
                annotations=[{"mention": "NFE2L2", "kind": "gene", "curie": "NCBIGene:4780", "confidence": 0.95}],
            )
            route.mock(return_value=Response(200, json={"entrezgene": 4780, "symbol": "NFE2L2", "taxid": 9606}))
            return res, await engine.resolve("NCBIGene:4780")
        finally:
            await engine.aclose()

    res, later = run(go())
    assert res.annotations[0].curie == "NCBIGene:4780" and res.incomplete and res.status == "needs_review"
    assert later is not None  # nothing wrong was remembered


def test_a_cut_off_answer_from_claude_is_a_model_failure(monkeypatch, capsys, fake_services):
    import anthropic
    import httpx2

    from biogrounder.brain import AnthropicBrain

    def cut_off(request):
        return httpx2.Response(
            200,
            json={
                "id": "m",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [{"type": "text", "text": '{"summary": "s", "funct'}],
                "stop_reason": "max_tokens",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    client = anthropic.AsyncAnthropic(
        api_key="t", http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(cut_off))
    )
    code, out = exit_code(monkeypatch, capsys, "analyze", TEXT, brain=AnthropicBrain("claude-opus-5-5", client=client))
    assert code == 3 and "valid structured answer" in out.err


def test_an_id_in_the_text_that_could_not_be_looked_up_is_said(monkeypatch, capsys, fake_services):
    from .conftest import mydisease

    def omim_down(request):
        return DOWN if "omim" in request.url.params.get("q", "").lower() else mydisease(request)

    fake_services.get(url__regex=r"https://mydisease\.info/v1/query.*").mock(side_effect=omim_down)
    text = "A boy with OMIM 310200 and Duchenne muscular dystrophy."
    code, out = exit_code(monkeypatch, capsys, "refer", text, brain=chat([READING, CHOICE]))
    answer = json.loads(out.out)
    assert code == 4 and answer["incomplete"] and any("OMIM 310200" in n for n in answer["notes"])
    [found] = answer["answer"]["identifiers written in the text"]
    assert found["refers_to"] is None and found["warnings"]


def test_a_fast_annotator_that_fails_is_said(monkeypatch, fake_services):
    monkeypatch.setenv("BIOPORTAL_API_KEY", "k")
    fake_services.post(url__regex=r"https://data\.bioontology\.org/annotator.*").mock(return_value=DOWN)
    res, _ = analyze(chat([READING, CHOICE]))
    assert any(n.startswith("lookup failed:") and "bioportal" in n for n in res.notes) and not res.incomplete


def test_literature_lookups_that_fail_are_warnings(monkeypatch, capsys, fake_services):
    good = json.loads(exit_code(monkeypatch, capsys, "neighbours", "MONDO:0010679", "--kind", "gene")[1].out)
    assert "NCBIGene:1756" in {n["neighbour"].get("curie") for n in good["neighbours"]}
    fake_services.get(url__regex=MYGENE).mock(return_value=Response(503))
    code, out = exit_code(monkeypatch, capsys, "neighbours", "MONDO:0010679", "--kind", "gene")
    assert code == 4 and json.loads(out.out)["warnings"]
    fake_services.get(url__regex=r"https://www\.ncbi\.nlm\.nih\.gov/research/pubtator3-api/relations.*").mock(
        return_value=DOWN
    )
    code, out = exit_code(monkeypatch, capsys, "connect", "rs113993960")
    assert code == 4 and json.loads(out.out)["warnings"]


def test_a_password_in_the_model_address_is_not_shown(own_folder, fake_services):
    def refused(request):
        raise httpx.ConnectError("refused")

    brain = OpenAICompatibleBrain(
        PROVIDERS["openai-compatible"],
        "m",
        "http://bob:gw-secret-123@llm.test/v1",
        client=httpx.AsyncClient(transport=httpx.MockTransport(refused)),
    )
    with pytest.raises(BrainError) as stop:
        analyze(brain)
    assert "gw-secret-123" not in str(stop.value) and "llm.test" in str(stop.value)
    [path] = (own_folder / "runs" / "records").iterdir()
    assert "gw-secret-123" not in path.read_text(encoding="utf-8")


def test_a_setting_keyed_by_a_number_does_not_stop_anything(own_folder, monkeypatch, capsys, fake_services):
    config = own_folder / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "\n2024: a note keyed by year\n", encoding="utf-8")
    code, out = exit_code(monkeypatch, capsys, "status")
    assert code == 0 and json.loads(out.out)["knowledge_fingerprint"]["config"]


def test_the_rest_of_the_exit_codes(monkeypatch, capsys, fake_services):
    assert exit_code(monkeypatch, capsys, "ask", "no-such-source", "x")[0] == 2
    assert exit_code(monkeypatch, capsys, "llm", "models")[0] == 5  # no model is set


def test_odd_answers_are_still_counted():
    assert record.hits_in({"results": [{"entries": None}, {"entries": [1]}]}) == 2  # a group, and one entry
