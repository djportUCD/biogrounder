"""Fixes that came out of a second 20-text trial (8 December 2026, release 0.3.2, a slow hosted model): a
phrase said across a list flagged as not in the text, a cell line's metastatic site read as its tissue, a slow
model reported as unreachable, a backward check with no time limit of its own, a shorter-form hit the command
line did not mark, and a gene left ungrounded for a species that is not searched."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from httpx import Response

from biogrounder.brain import BrainError, BrainTimeout, make_brain
from biogrounder.cli import main as cli_main
from biogrounder.config import Settings
from biogrounder.models import Reading
from biogrounder.pipeline import Engine, _species_notes
from biogrounder.validation import across_a_list, in_text, text_support

from .test_confidence import CHOICE, READING, _analyze, _mention, checking  # noqa: F401  (a fixture)
from .test_llm import env_keys_only, settings_for  # noqa: F401  (a fixture)
from .test_trial_fixes import A549, _ann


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
