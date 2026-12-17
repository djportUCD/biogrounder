"""Fixes that came out of a 20-text trial with a hosted open model (December 2026): describing words that hid a
term, a text-support check that flagged correct terms, cell lines forced into cell types, the same ID twice,
a gene shown for another species, model-specific request fields, and a wait on a slow outside service."""

from __future__ import annotations

import asyncio
import json

import pytest
from httpx import Response

from biogrounder.brain import BrainError, make_brain
from biogrounder.config import Settings
from biogrounder.export import run_to_kgx
from biogrounder.knowledge import KnowledgeStore
from biogrounder.models import Annotation, Correction, Mention, Relation
from biogrounder.pipeline import Engine, _merge_same_id, _species_notes
from biogrounder.textsim import named_by_end, normalize, shorter_forms
from biogrounder.validation import text_support

from . import conftest
from .conftest import FakeAnthropic
from .test_core import make_engine
from .test_llm import env_keys_only, settings_for  # noqa: F401  (a fixture)


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ comparing words
def test_text_is_folded_the_same_way_for_search_and_for_the_support_check():
    assert normalize("TGF-β1") == normalize("TGF-beta1")  # Greek letters as ontology labels spell them
    assert normalize("café-au-lait spots") == normalize("Cafe-au-lait spot")  # accents and plurals
    assert text_support("Goblet cells line the airway.", "goblet cell", [], "", False) == "label"
    assert text_support("Spinal cord injuries in rats.", "spinal cord injury", [], "", False) == "label"
    assert text_support("Raised TGF-β in serum.", "TGF-beta", [], "", False) == "label"


def test_a_mention_that_is_in_the_text_is_support_of_the_weakest_kind():
    text = "The mice were fed a high-fat diet."
    assert text_support(text, "Mus musculus", ["house mouse"], "", False, mention="mice") == "mention"
    assert text_support(text, "Mus musculus", ["house mouse"], "", False, mention="rodents") == "none"
    assert text_support(text, "Mus musculus", [], "", True, mention="mice") == "implied"  # implied stays implied
    assert text_support(text, "Mus musculus", ["mice"], "", False, mention="mice") == "synonym"  # names come first


def test_a_short_acronym_is_not_the_plural_of_a_common_word():
    aids = ("acquired immunodeficiency syndrome", ["AIDS"], "", False)
    assert text_support("First aid was given at the scene.", *aids) == "none"
    assert text_support("Patients with AIDS were enrolled.", *aids) == "abbreviation"
    assert text_support("Each well held 50 \u00b5l of medium.", "some gene", ["MUL"], "", False) == "none"
    assert text_support("ACHONDROPLASIA was diagnosed.", "achondroplasia", [], "", False) == "label"  # not an acronym


def test_shorter_forms_drop_leading_words_only():
    assert shorter_forms("primary rat hepatocytes") == ["rat hepatocytes", "hepatocytes"]
    assert shorter_forms("human peripheral blood") == ["peripheral blood", "blood"]
    assert shorter_forms("hepatocytes") == []
    assert shorter_forms("cancer of the lung") == []  # the head is not the last word: left alone
    # A negated phrase is not a kind of the thing it negates.
    for negated in ("no seizures", "non-ciliated epithelial cells", "non ciliated epithelial cells", "not obese mice"):
        assert shorter_forms(negated) == []
    assert shorter_forms("absent T cells") == [] and shorter_forms("anti cancer drug") == []
    # A word that names nearly everything of its kind is not offered.
    assert shorter_forms("EpiAirway cells") == [] and shorter_forms("lymph node assay") == ["node assay"]
    assert named_by_end("Primary rat hepatocytes", ["hepatocyte", "liver parenchymal cell"]) == "hepatocytes"
    assert named_by_end("the liver", ["liver"]) == ""  # the phrase itself is the name
    assert named_by_end("Weak muscles", ["Muscle weakness"]) == ""
    assert named_by_end("Duchenne muscular dystrophy (DMD)", ["Duchenne muscular dystrophy", "DMD"]) == ""


# ------------------------------------------------------------------ one analysis, four of the fixes
HEPATOCYTE = {"label": "hepatocyte", "onto": "cl", "syn": ["liver parenchymal cell"], "desc": "", "xrefs": []}
TEXT = (
    "Primary rat hepatocytes were exposed to test chemicals. Weak muscles and a loss of strength were scored in the "
    "donor animals."
)


def _mention(text: str, kind: str, query: str) -> dict:
    return {"text": text, "kind": kind, "query": query, "alt_queries": [], "evidence": "", "implied": False}


READING = {
    "summary": "s",
    "function": "f",
    "mechanism": "m",
    "why": "w",
    "mentions": [
        _mention("Primary rat hepatocytes", "cell_type", "primary rat hepatocytes"),
        _mention("Weak muscles", "phenotype", "muscle weakness"),
        _mention("loss of strength", "phenotype", "muscular weakness"),
        _mention("test chemicals", "chemical", "test chemicals"),
    ],
    "relations": [],
}
CHOICE = {
    "decisions": [
        {"mention_index": 0, "curie": "CL:0000182", "match_type": "exact", "confidence": 0.9, "rationale": "liver"},
        {"mention_index": 1, "curie": "HP:0001324", "match_type": "exact", "confidence": 0.9, "rationale": "weak"},
        {"mention_index": 2, "curie": "HP:0001324", "match_type": "exact", "confidence": 0.8, "rationale": "same"},
        {"mention_index": 3, "curie": None, "match_type": "none", "confidence": 0.0, "rationale": "a placeholder"},
    ],
    "notes": "",
}


def _analyze(text: str = TEXT, reading: dict = READING, choice: dict = CHOICE, prepare=None):
    async def go():
        engine = make_engine(FakeAnthropic([reading, choice]))
        if prepare:
            prepare(engine)
        res = await engine.analyze(text)
        await engine.aclose()
        return res

    return run(go())


@pytest.mark.usefixtures("missed_listed_only")
def test_describing_words_duplicates_and_placeholders(knowledge_dir, fake_services, monkeypatch):
    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)
    res = _analyze()
    cell, weak, placeholder = res.annotations  # the two phrases for one ID are one annotation

    # 'primary rat hepatocytes' finds nothing; its head word finds the term, which is then broader, not exact.
    assert cell.curie == "CL:0000182" and cell.match_type == "broader"
    assert "shorter phrase 'hepatocytes'" in cell.rationale and cell.text_support == "label"

    # Neither phrase is a name of the term, but both are in the text: support 'mention', and no review for that.
    assert weak.curie == "HP:0001324" and weak.mention == "Weak muscles" and weak.text_support == "mention"
    assert weak.other_mentions == ["loss of strength"]
    assert any("both grounded to HP:0001324" in n for n in res.notes)

    # A phrase left ungrounded is reported, and is not by itself a reason for a person to look.
    assert placeholder.curie is None and "'test chemicals' could not be grounded" in res.notes
    assert res.status == "auto" and res.review_reasons == []

    # The saved run says how long each step took and how the model was asked for structured output.
    assert {"read", "retrieve", "choose", "verify", "connect", "scan_wait", "total"} <= set(res.timings)
    assert res.structured_output == "json_schema" and res.model_served == "claude-opus-5-5"


def test_ungrounded_phrases_can_still_be_sent_to_review(knowledge_dir, fake_services, monkeypatch):
    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)
    cfg = knowledge_dir / "config.yaml"
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("review_ungrounded: false", "review_ungrounded: true"),
        encoding="utf-8",
    )
    res = _analyze()
    assert res.status == "needs_review" and "'test chemicals' could not be grounded" in res.review_reasons


def test_an_exact_match_is_not_replaced_by_a_shorter_one(knowledge_dir, fake_services, monkeypatch):
    # A term that only the last word names: it would be found by the shorter form 'weakness'.
    weakness = {"label": "weakness", "onto": "hp", "syn": [], "desc": "", "xrefs": []}
    monkeypatch.setitem(conftest.TERMS, "HP:9000001", weakness)

    async def go():
        engine = Engine(Settings())
        found = await engine.ground(
            [
                Mention(text="muscle weakness", kind="phenotype", query="progressive muscle weakness"),
                Mention(text="progressive muscle weakness", kind="phenotype", query="progressive muscle weakness"),
            ]
        )
        await engine.aclose()
        return found

    named, described = run(go())
    # The words of the text name a term: nothing shorter is looked for.
    assert named.candidates[0].curie == "HP:0001324" and not any(c.matched_as for c in named.candidates)
    # No term is named by the whole phrase: the longest shorter form that names one is used, and only that one.
    assert [(c.curie, c.matched_as) for c in described.candidates] == [("HP:0001324", "muscle weakness")]


def test_a_term_the_calling_ai_found_by_a_shorter_phrase_is_broader_and_not_learned(
    knowledge_dir, fake_services, monkeypatch
):
    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)
    pick = {"mention": "Primary rat hepatocytes", "kind": "cell_type", "curie": "CL:0000182", "confidence": 0.95}

    async def go():
        engine = Engine(Settings())
        [g] = await engine.ground([Mention(text="Primary rat hepatocytes", kind="cell_type", query="rat hepatocytes")])
        res = await engine.record_client_analysis(
            "Primary rat hepatocytes were cultured.", "s", "f", "m", "w", [], [pick | {"match_type": "exact"}]
        )
        await engine.aclose()
        return g, res

    g, res = run(go())
    assert g.candidates[0].matched_as == "hepatocytes"  # ground_terms says how the term was found
    [cell] = res.annotations
    assert cell.match_type == "broader" and "shorter phrase 'hepatocytes'" in cell.rationale
    assert res.learned == []  # 'primary rat hepatocytes' is not another way of saying 'hepatocyte'


def test_a_mention_the_model_gave_no_decision_for_goes_to_review(knowledge_dir, fake_services, monkeypatch):
    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)
    cut_short = {"decisions": CHOICE["decisions"][:1], "notes": ""}  # an answer that stopped after one mention
    res = _analyze(choice=cut_short)
    assert res.status == "needs_review"
    assert "'Weak muscles': the model returned no decision for it" in res.review_reasons
    assert not any("Weak muscles" in n for n in res.notes)


def test_a_correction_or_relation_can_name_a_phrase_listed_under_another(knowledge_dir, fake_services, monkeypatch):
    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)
    reading = READING | {
        "relations": [
            Relation(subject="loss of strength", predicate="seen in", object="Primary rat hepatocytes").model_dump()
        ]
    }

    async def go():
        engine = make_engine(FakeAnthropic([reading, CHOICE]))
        res = await engine.analyze(TEXT)
        edges = run_to_kgx(res)["edges"]
        bad = await engine.feedback(res.run_id, [Correction(mention="loss of strength", correct_curie="HP:9999999")])
        untouched = engine.store.get_run(res.run_id)
        await engine.feedback(res.run_id, [Correction(mention="loss of strength", correct_curie="HP:0003701")])
        saved = engine.store.get_run(res.run_id)
        await engine.aclose()
        return edges, bad, untouched, saved

    edges, bad, untouched, saved = run(go())
    # A correction whose ID does not exist changes nothing: the phrase stays listed where it was.
    assert bad["problems"] and len(untouched.annotations) == len(saved.annotations) - 1
    assert [a.other_mentions for a in untouched.annotations if a.mention == "Weak muscles"] == [["loss of strength"]]
    # 'loss of strength' was merged into the annotation for 'Weak muscles'; a relation that names it still has its ID.
    assert any(e["subject"] == "HP:0001324" and e["object"] == "CL:0000182" for e in edges)
    # A correction for that phrase changes that phrase, not the one it was listed under.
    by = {a.mention: a for a in saved.annotations}
    assert by["Weak muscles"].curie == "HP:0001324" and by["Weak muscles"].other_mentions == []
    assert by["loss of strength"].curie == "HP:0003701"


# ------------------------------------------------------------------ outside annotators as support
def test_an_outside_annotator_that_found_the_same_id_supports_the_term(knowledge_dir, fake_services):
    reading = {**READING, "mentions": [_mention("loss of power", "phenotype", "muscle weakness")]}
    choice = {"decisions": [CHOICE["decisions"][1] | {"mention_index": 0}], "notes": ""}
    hint = {"text": "feeble", "curie": "HP:0001324", "label": "Muscle weakness", "source": "pubtator_text", "start": 9}

    def with_hint(found: bool):
        def prepare(engine):
            async def annotate(text, fast_only=False, slow_only=False):
                return {"annotators": ["pubtator_text"], "hints": [hint] if slow_only and found else []}

            engine.sources.annotate = annotate

        return prepare

    # The model's words are not in the text, and nor are the term's names: unsupported, so a person should look.
    alone = _analyze("The boy was feeble.", reading, choice, with_hint(False))
    assert alone.annotations[0].text_support == "none" and alone.status == "needs_review"
    assert any("contains neither" in r for r in alone.review_reasons)
    # The same answer, but an outside annotator found that very ID in the text.
    agreed = _analyze("The boy was feeble.", reading, choice, with_hint(True))
    assert agreed.annotations[0].text_support == "annotator" and agreed.status == "auto"
    assert agreed.learned == []  # 'loss of power' is not in the text: there is nothing to learn it from
    # A phrase that is in the text is learned as before; the annotator's agreement does not stand in its way.
    said = "The boy had a loss of power."
    for found in (False, True):
        res = _analyze(said, reading, choice, with_hint(found))
        assert res.annotations[0].text_support == ("annotator" if found else "mention")
        assert [row.split(" (")[0] for row in res.learned] == ["loss of power -> HP:0001324"]


def test_the_answer_does_not_wait_past_the_limit_for_the_slow_text_scan(knowledge_dir, fake_services, monkeypatch):
    monkeypatch.setitem(conftest.TERMS, "CL:0000182", HEPATOCYTE)
    cfg = knowledge_dir / "config.yaml"
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("scan_wait_seconds: 120", "scan_wait_seconds: 1"), encoding="utf-8"
    )

    def prepare(engine):
        async def annotate(text, fast_only=False, slow_only=False):
            if slow_only:
                await asyncio.sleep(60)  # a queue that does not answer in time
            return {"annotators": [], "hints": []}

        read = engine.brain.read

        async def slow_read(*args, **kw):
            await asyncio.sleep(1.2)  # the model alone takes longer than the limit
            return await read(*args, **kw)

        engine.sources.annotate, engine.brain.read = annotate, slow_read

    res = _analyze(prepare=prepare)
    assert any(n.startswith("slow text scan: had not answered 1 s into the analysis") for n in res.notes)
    # The limit runs from the start of the analysis, so by the time the terms are chosen it is already spent.
    assert res.timings["scan_wait"] < 0.5 and res.timings["total"] < 30
    assert res.status == "auto"  # reported, and not a reason for review


# ------------------------------------------------------------------ the same ID twice; genes of another species
def _ann(mention, curie, support, **kw):
    return Annotation(mention=mention, kind=kw.pop("kind", "other"), curie=curie, text_support=support, **kw)


def test_the_better_supported_of_two_annotations_for_one_id_is_kept():
    notes: list[str] = []
    merged = _merge_same_id(
        [
            _ann("nuclei of the basal ganglia", "UBERON:0010011", "mention", confidence=0.9),
            _ann("unrelated", None, None),
            _ann("basal ganglia", "UBERON:0010011", "synonym", confidence=0.7),
            _ann("DNA damage", "GO:0006974", "label", implied=True, confidence=0.9),
            _ann("DNA damage", "GO:0006974", "label", confidence=0.8),
        ],
        notes,
    )
    assert [(a.mention, a.curie, a.implied) for a in merged] == [
        ("basal ganglia", "UBERON:0010011", False),  # support by a synonym beats support by the mention
        ("unrelated", None, False),
        ("DNA damage", "GO:0006974", False),  # the same words twice: the one named in the text stays
    ]
    assert merged[0].other_mentions == ["nuclei of the basal ganglia"] and merged[2].other_mentions == []
    assert len(notes) == 1 and "basal ganglia" in notes[0]  # the same words twice need no note


def test_a_gene_of_a_species_that_is_not_searched_says_so():
    def answer(*organisms):
        gene = _ann("Bsep", "NCBIGene:27413", "synonym", kind="gene", label="Abcb11 (mouse): ATP binding cassette B11")
        return [gene, *(_ann(m, c, "label", kind="organism", label=lab) for m, c, lab in organisms)]

    rat = ("rat", "NCBITaxon:10116", "Rattus norvegicus")
    mouse = ("mice", "NCBITaxon:10090", "Mus musculus")
    anns = answer(rat)
    [note] = _species_notes(anns, "human,mouse")
    assert "is the mouse gene" in note and "Rattus norvegicus" in note and "gene_species" in note
    assert anns[0].rationale.startswith("[the mouse gene: genes are not searched in Rattus norvegicus]")
    assert _species_notes(answer(rat, mouse), "human,mouse") == []  # the text is about mice too
    genus = ("mice", "NCBITaxon:10088", "Mus <genus>")  # 'mice' grounded to the genus is still mouse
    assert (
        _species_notes(answer(rat, genus), "human,mouse") == [] and _species_notes(answer(genus), "human,mouse") == []
    )
    assert _species_notes(answer(rat), "human,mouse,rat") == []  # rat is searched: nothing to explain
    assert _species_notes(answer(), "human,mouse") == []  # no species named
    # An organism that is not a host whose genes could be meant says nothing about the gene.
    virus = ("SARS-CoV-2", "NCBITaxon:2697049", "Severe acute respiratory syndrome coronavirus 2")
    assert _species_notes(answer(virus), "human,mouse") == []
    dog = ("dogs", "NCBITaxon:9615", "Canis lupus familiaris")
    dog_gene = _ann("INS", "NCBIGene:483665", "synonym", kind="gene", label="INS (taxon 9615): insulin")
    assert _species_notes([dog_gene, _ann(*dog[:2], "label", kind="organism", label=dog[2])], "human,mouse") == []


# ------------------------------------------------------------------ cell lines
A549 = {
    "accession-list": [{"type": "primary", "value": "CVCL_0023"}],
    "name-list": [{"type": "identifier", "value": "A-549"}, {"type": "synonym", "value": "A549"}],
    "category": "Cancer cell line",
    "species-list": [{"iri": "http://purl.obolibrary.org/obo/NCBITaxon_9606", "label": "Homo sapiens (Human)"}],
    "disease-list": [{"iri": "http://purl.obolibrary.org/obo/NCIT_C3512", "label": "Lung adenocarcinoma"}],
    "derived-from-site-list": [
        {
            "site": {
                "value": "Lung",
                "xref-list": [{"iri": "http://purl.obolibrary.org/obo/UBERON_0002048", "label": "lung"}],
            }
        }
    ],
    "xref-list": [{"database": "CLO", "iri": "http://purl.obolibrary.org/obo/CLO_0001601"}, {"database": "ATCC"}],
}
SUBLINE = {
    "accession-list": [{"type": "primary", "value": "CVCL_YZ46"}],
    "name-list": [{"type": "identifier", "value": "A549 DHODH-/-"}, {"type": "synonym", "value": "DHODH-/- A549"}],
}


BJ = {
    "accession-list": [{"type": "primary", "value": "CVCL_3653"}],
    "name-list": [{"type": "identifier", "value": "BJ [Human fibroblast]"}],
}


def _cellosaurus(router) -> list:
    asked = []

    def search(request):
        asked.append(dict(request.url.params))
        return Response(200, json={"Cellosaurus": {"cell-line-list": [A549, SUBLINE, BJ]}})

    def record(request):
        if request.url.path.endswith("/CVCL_0023"):
            return Response(200, json={"Cellosaurus": {"cell-line-list": [A549]}})
        return Response(404, json={"code": 404, "message": "Item not found"})

    router.get(url__regex=r"https://api\.cellosaurus\.org/search/cell-line.*").mock(side_effect=search)
    router.get(url__regex=r"https://api\.cellosaurus\.org/cell-line/.*").mock(side_effect=record)
    return asked


def test_a_named_cell_line_is_grounded_as_a_cell_line(knowledge_dir, fake_services):
    asked = _cellosaurus(fake_services)

    async def go():
        engine = Engine(Settings())
        assert engine.store.ontologies_for("cell_line") == ["cellosaurus", "clo"]
        [g] = await engine.ground(
            [Mention(text="A549 cells", kind="cell_line", query="A549 human lung epithelial cells")]
        )
        [bj] = await engine.ground([Mention(text="BJ fibroblasts", kind="cell_line", query="BJ fibroblasts")])
        assert [c.curie for c in bj.candidates] == ["Cellosaurus:CVCL_3653"]  # named 'BJ [Human fibroblast]' there
        res = await engine.record_client_analysis(
            "A549 human lung epithelial cells were exposed to smoke.",
            "s",
            "f",
            "m",
            "w",
            [],
            [
                {"mention": "A549", "kind": "cell_line", "curie": "Cellosaurus:CVCL_0023", "confidence": 0.95},
                {"mention": "made-up line", "kind": "cell_line", "curie": "Cellosaurus:CVCL_ZZZZ", "confidence": 0.9},
            ],
        )
        await engine.aclose()
        return g, res

    g, res = run(go())
    # Only the line itself, not the engineered subline the same search returns; 'cells' is not part of its name.
    assert [c.curie for c in g.candidates] == ["Cellosaurus:CVCL_0023"]
    # The line's name comes first in such a phrase: the whole phrase, then its first two words, then the first.
    wanted = {'idsy:"A549 human lung epithelial"', 'idsy:"A549 human"', 'idsy:"A549"'}
    assert wanted <= {a["q"] for a in asked}
    assert "the donor had: Lung adenocarcinoma" in g.candidates[0].definition
    # Cellosaurus IDs are Cellosaurus's to verify: the ontology service is asked for CLO only.
    searched = {
        c.request.url.params.get("ontology") for c in fake_services.calls if "ols4/api/search" in str(c.request.url)
    }
    assert searched == {"clo"}

    line, invented = res.annotations
    assert line.label == "A-549" and line.id_check == "valid" and line.text_support == "synonym"
    assert line.codes["Cellosaurus"] == ["CVCL_0023"] and line.codes["Cell Line Ontology"] == ["0001601"]
    # Where the line came from is told as its origin, not as a disease the text is about.
    origin = {(r["relation"], r["id"]) for r in line.related}
    assert origin == {
        ("species of origin", "NCBITaxon:9606"),
        ("derived from", "UBERON:0002048"),
        ("disease of the donor", "NCIT:C3512"),
    }
    assert invented.curie is None and any("CVCL_ZZZZ" in r and "not found" in r for r in res.review_reasons)
    assert [e["id"] for e in res.references()["cell lines"]] == ["Cellosaurus:CVCL_0023"]


# ------------------------------------------------------------------ model-specific request fields
class HostedServer:
    """An OpenAI-compatible server for open models: JSON schema works, and it names the checkpoint it served."""

    def __init__(self, answers: list[dict], refuse: str = ""):
        self.answers, self.refuse, self.bodies = list(answers), refuse, []

    def chat(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        if self.refuse:
            return Response(400, json={"error": {"message": self.refuse}})
        message = {"role": "assistant", "content": json.dumps(self.answers.pop(0))}
        return Response(
            200, json={"model": "openai/gpt-oss-120b", "choices": [{"finish_reason": "stop", "message": message}]}
        )


def _hosted(monkeypatch, extra: str) -> Settings:
    return settings_for(
        monkeypatch,
        "openai-compatible",
        BIOGROUNDER_LLM_URL="http://llm.test/v1",
        BIOGROUNDER_MODEL="gpt-oss",
        BIOGROUNDER_LLM_EXTRA_BODY=extra,
    )


@pytest.mark.usefixtures("env_keys_only")
def test_extra_request_fields_reach_the_server_and_the_run_names_the_model(knowledge_dir, fake_services, monkeypatch):
    from .test_core import CHOICE as DMD_CHOICE
    from .test_core import READING as DMD_READING

    server = HostedServer([DMD_READING, DMD_CHOICE])
    fake_services.post("http://llm.test/v1/chat/completions").mock(side_effect=server.chat)
    extra = json.dumps({"reasoning_effort": "low", "cache_salt": "s3", "model": "another", "messages": []})

    async def go():
        engine = Engine(_hosted(monkeypatch, extra))
        res = await engine.analyze("Loss of dystrophin at the sarcolemma causes Duchenne muscular dystrophy.")
        await engine.aclose()
        return res

    res = run(go())
    assert len(server.bodies) == 2
    for body in server.bodies:
        assert body["reasoning_effort"] == "low" and body["cache_salt"] == "s3"
        assert body["model"] == "gpt-oss" and body["messages"]  # the request's own fields cannot be replaced
    assert res.brain == "openai-compatible:gpt-oss" and res.model_served == "openai/gpt-oss-120b"
    assert res.structured_output == "json_schema"


@pytest.mark.usefixtures("env_keys_only")
def test_a_refused_extra_field_is_reported_as_that(knowledge_dir, fake_services, monkeypatch):
    server = HostedServer([], refuse="Invalid value for 'reasoning_effort': expected low, medium or high")
    fake_services.post("http://llm.test/v1/chat/completions").mock(side_effect=server.chat)

    async def go(extra: str = '{"reasoning_effort": "max", "stream": true}'):
        brain = make_brain(_hosted(monkeypatch, extra))
        try:
            await brain.read("Some text.", [], [], [])
        finally:
            await brain.aclose()
        return brain

    with pytest.raises(BrainError, match="BIOGROUNDER_LLM_EXTRA_BODY"):
        run(go())
    assert len(server.bodies) == 1  # not retried in simpler output modes: the output form was not the problem

    # A refusal that names the field without quotes is the same case, and the rejected value is not repeated.
    server = HostedServer([], refuse="Unrecognized request argument supplied: cache_salt (got my-private-salt)")
    fake_services.post("http://llm.test/v1/chat/completions").mock(side_effect=server.chat)
    with pytest.raises(BrainError, match="BIOGROUNDER_LLM_EXTRA_BODY") as refused:
        run(go('{"cache_salt": "my-private-salt"}'))
    assert len(server.bodies) == 1 and "my-private-salt" not in str(refused.value)

    # A long refusal is shortened after the value is taken out, and a value inside an object is taken out too.
    server = HostedServer([], refuse="cache_salt " + "x" * 280 + " my-private-salt and deep-private-value")
    fake_services.post("http://llm.test/v1/chat/completions").mock(side_effect=server.chat)
    with pytest.raises(BrainError, match="BIOGROUNDER_LLM_EXTRA_BODY") as refused:
        run(go('{"cache_salt": "my-private-salt", "metadata": {"tags": ["deep-private-value"]}}'))
    assert "my-priv" not in str(refused.value) and "deep-priv" not in str(refused.value)

    # A refusal of the structured-output form is still answered by trying the simpler forms.
    server = HostedServer([], refuse="response_format json_schema is not supported; reasoning_effort was accepted")
    fake_services.post("http://llm.test/v1/chat/completions").mock(side_effect=server.chat)
    with pytest.raises(BrainError, match="error 400"):
        run(go())
    assert ["response_format" in b for b in server.bodies] == [True, True, False]  # schema, JSON mode, prompt
    assert all("stream" not in b for b in server.bodies)  # a field the answer could not be read with is not sent

    with pytest.raises(BrainError, match="not valid JSON"):
        make_brain(_hosted(monkeypatch, "{reasoning_effort: low}"))
    with pytest.raises(BrainError, match="must be a JSON object"):
        make_brain(_hosted(monkeypatch, '["reasoning_effort"]'))


# ------------------------------------------------------------------ a folder seeded by an earlier release
def test_a_source_added_by_a_later_release_reaches_a_folder_seeded_before_it(tmp_path, monkeypatch):
    from biogrounder import config

    def catalogue(folder, *ids):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "sources.yaml").write_text(
            "sources:\n" + "".join(f"  - id: {i}\n    adapter: {i}\n" for i in ids), encoding="utf-8"
        )

    package, mine = tmp_path / "package", tmp_path / "mine"
    catalogue(package, "monarch", "reactome", "cellosaurus")  # this release
    catalogue(mine / config.SHIPPED, "monarch", "reactome")  # what the folder was seeded from
    catalogue(mine, "monarch")  # the person removed reactome
    monkeypatch.setattr(config, "SEED_KNOWLEDGE", package)
    # The new source arrives; the removed one stays removed.
    assert [s["id"] for s in KnowledgeStore(mine).list_sources_raw()] == ["monarch", "cellosaurus"]
    # A folder that was not seeded from a package (a checkout, a custom folder) is left as it is.
    catalogue(tmp_path / "custom", "monarch")
    assert [s["id"] for s in KnowledgeStore(tmp_path / "custom").list_sources_raw()] == ["monarch"]
    # Release 0.2.0 seeded the home folder and kept no record of it: what it shipped is known, so the new
    # source arrives there too, and a source the person removed from it (reactome) is not put back.
    monkeypatch.setattr(config, "USER_KNOWLEDGE", tmp_path / "custom")
    assert [s["id"] for s in KnowledgeStore(tmp_path / "custom").list_sources_raw()] == ["monarch", "cellosaurus"]
