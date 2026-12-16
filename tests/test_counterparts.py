"""A text about a species genes are not searched in (rat, pig, dog, ...): the gene of a searched species that a
published orthology source pairs with the text's own is offered, and labelled as the counterpart it is."""

from __future__ import annotations

import asyncio
import time

import pytest
from httpx import Response

from biogrounder import sources
from biogrounder.brain import CHOOSE_SYSTEM, check_prompt, format_candidates
from biogrounder.config import Settings
from biogrounder.export import run_to_kgx
from biogrounder.models import Annotation, Correction, Mention
from biogrounder.phenopacket import run_to_phenopacket
from biogrounder.pipeline import Engine
from biogrounder.species import Concept, gene_species_of, not_searched, species_of

from .conftest import FakeAnthropic
from .test_core import make_engine, run

NCBI = r"https://api\.ncbi\.nlm\.nih\.gov/datasets/v2/gene/id/.*"
TEXT = "Bsep was measured in rat hepatocytes."
MOUSE = {"mention": "Bsep", "kind": "gene", "curie": "NCBIGene:27413", "match_type": "exact", "confidence": 0.95}
HUMAN = MOUSE | {"curie": "NCBIGene:8647"}


def said(mention: str, kind: str) -> dict:
    """A concept the text names that was given no ID."""
    return {"mention": mention, "kind": kind, "curie": None, "rationale": "none fits"}


def record(*picks, text: str = TEXT):
    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(text, "s", "f", "m", "w", [], list(picks))
        await engine.aclose()
        return res

    return run(go())


def offered(*mentions: tuple[str, str]):
    async def go():
        engine = Engine(Settings())
        out = await engine.ground([Mention(text=t, kind=k, query=t) for t, k in mentions])
        await engine.aclose()
        return out

    return run(go())


def pairs(candidates) -> dict[str, list[str]]:
    return {c.curie: [p.gene for p in c.counterpart_of] for c in candidates}


# ------------------------------------------------------------------ which species a text names
@pytest.mark.parametrize(
    ("concept", "names"),
    [
        (Concept("cell_type", ["primary rat hepatocytes"]), ["rat"]),
        (Concept("anatomy", ["Porcine skin"]), ["taxon 9823"]),
        (Concept("anatomy", ["guinea pig skin"]), ["taxon 10141"]),  # not a pig
        (Concept("gene", ["rat Bsep"]), ["rat"]),
        (Concept("organism", ["rats"], "NCBITaxon:10114", "Rattus"), ["rat"]),  # the genus is still rat
        (Concept("organism", ["beagles"], "NCBITaxon:9615", "Canis lupus familiaris"), ["taxon 9615"]),
        (Concept("organism", ["rats"]), ["rat"]),  # left without an ID: its words say it
        (Concept("organism", ["rat hepatitis E virus"]), []),
        (Concept("anatomy", ["fetal bovine serum"]), []),  # what cells are grown in
        (Concept("gene", ["rat sarcoma viral oncogene"]), []),
        (Concept("chemical", ["rabbit anti-Bsep antibody"]), []),
        (Concept("cell_type", ["separate strategies"]), []),  # 'rat' inside other words
    ],
)
def test_the_species_a_concept_names(concept, names):
    assert [s.name for s in species_of([concept]).named.values()] == names


def test_a_species_is_searched_by_name_or_by_taxon_id():
    rat = species_of([Concept("organism", ["rat"], "NCBITaxon:10116", "Rattus norvegicus")]).named
    assert [s.label for s in not_searched(rat, "human,mouse")] == ["Rattus norvegicus"]
    assert not_searched(rat, "human, Rat") == [] and not_searched(rat, "9606,10116") == []
    assert gene_species_of("Abcb11 (mouse): ATP-binding (ABC) cassette") == "mouse" and gene_species_of(None) is None


# ------------------------------------------------------------------ what is offered
@pytest.mark.parametrize("rat", [("rat hepatocytes", "cell_type"), ("rat", "organism")])
def test_the_counterpart_is_marked_among_the_candidates(knowledge_dir, fake_services, rat):
    _, bsep = out = offered(rat, ("Bsep", "gene"))
    assert pairs(bsep.candidates) == {"NCBIGene:27413": ["NCBIGene:83569"], "NCBIGene:8647": ["NCBIGene:83569"]}
    shown = format_candidates(out, [["cl"], ["ncbigene"]])
    assert "counterpart of Rattus norvegicus Abcb11 (NCBIGene:83569)" in shown
    assert "marked `counterpart of`" in CHOOSE_SYSTEM  # and the model is told what the mark means


def test_nothing_is_marked_or_asked_when_the_text_names_a_searched_species_or_none(knowledge_dir, fake_services):
    route = fake_services.get(url__regex=NCBI)
    asked = route.call_count
    for others in ([], [("mouse hepatocytes", "cell_type")], [("rats and mice", "organism"), ("rat liver", "anatomy")]):
        *_, bsep = offered(*others, ("Bsep", "gene"))
        assert bsep.candidates and not any(c.counterpart_of for c in bsep.candidates)
    assert route.call_count == asked


# ------------------------------------------------------------------ what is saved
def test_a_chosen_counterpart_is_labelled_everywhere_and_not_learned(knowledge_dir, fake_services):
    res = record(MOUSE, said("rat hepatocytes", "cell_type"))
    gene = res.annotations[0]
    [pair] = gene.counterpart_of
    assert (pair.species, pair.taxon, pair.gene, pair.symbol, pair.source) == (
        "Rattus norvegicus",
        "NCBITaxon:10116",
        "NCBIGene:83569",
        "Abcb11",
        "ncbi_orthologs",
    )
    assert gene.curie == "NCBIGene:27413" and gene.rationale.startswith("[the mouse counterpart of Rattus norvegicus")
    assert any("is the mouse counterpart of the text's own gene" in n for n in res.notes) and res.status == "auto"
    assert res.references()["genes"][0]["counterpart_of"][0]["gene"] == "NCBIGene:83569"
    assert res.learned == []  # 'Bsep' here means the rat gene: learned for the mouse one it would lose the label
    edges = [e for e in run_to_kgx(res)["edges"] if e["predicate"] == "biolink:orthologous_to"]
    assert [(e["subject"], e["object"]) for e in edges] == [("NCBIGene:27413", "NCBIGene:83569")]
    [left] = [x for x in run_to_phenopacket(res)["left_out"] if x["id"] == "NCBIGene:27413"]
    assert "counterpart of the subject's own" in left["why"]


def test_the_same_gene_in_a_mouse_text_is_learned_and_has_no_label(knowledge_dir, fake_services):
    res = record(MOUSE, said("mouse hepatocytes", "cell_type"), text="Bsep was measured in mouse hepatocytes.")
    assert res.annotations[0].counterpart_of == [] and len(res.learned) == 1
    assert "counterpart_of" not in res.references()["genes"][0] and not any("counterpart" in n for n in res.notes)


def test_a_species_without_a_short_name_and_a_gene_with_no_recorded_pair(knowledge_dir, fake_services):
    pig = said("porcine liver", "anatomy")
    res = record(MOUSE, pig, text="Bsep in porcine liver.")
    assert [c.gene for c in res.annotations[0].counterpart_of] == ["NCBIGene:100518154"]
    res = record(HUMAN, pig, text="Bsep in porcine liver.")  # NCBI pairs no pig gene with this one
    assert res.annotations[0].counterpart_of == []
    assert any("does not list it as the counterpart of a gene of Sus scrofa" in n for n in res.notes)


def test_the_answer_goes_out_without_the_label_when_ncbi_fails_or_is_slow(knowledge_dir, fake_services, monkeypatch):
    rat = said("rat hepatocytes", "cell_type")
    fake_services.get(url__regex=NCBI).mock(return_value=Response(400))
    res = record(MOUSE, rat)
    assert res.annotations[0].curie == "NCBIGene:27413" and res.annotations[0].counterpart_of == []
    assert any("is the mouse gene" in n and "could not be checked (ncbi_orthologs" in n for n in res.notes)

    async def never(request):
        await asyncio.sleep(30)

    monkeypatch.setattr(sources, "ORTHOLOG_SECONDS", 0.2)
    fake_services.get(url__regex=NCBI).mock(side_effect=never)
    res = record(MOUSE, rat)
    assert any("did not answer within 0.2 s" in n for n in res.notes) and res.status == "auto"


def test_the_source_can_be_turned_off(knowledge_dir, fake_services):
    src = knowledge_dir / "sources.yaml"
    text = src.read_text(encoding="utf-8")
    on = "adapter: ncbi_orthologs" + chr(10) + "    enabled: true"
    assert on in text
    src.write_text(text.replace(on, on.replace("true", "false")), encoding="utf-8")
    res = record(MOUSE, said("rat hepatocytes", "cell_type"))
    assert res.annotations[0].counterpart_of == []
    [note] = [n for n in res.notes if "NCBIGene:27413" in n]
    assert "is the mouse gene" in note and "checked" not in note


# ------------------------------------------------------------------ with a model on the server
def analyze(curie: str | None, cells: tuple[str, str] = ("rat hepatocytes", "rat hepatocytes")):
    reading = {
        "summary": "s",
        "function": "f",
        "mechanism": "m",
        "why": "w",
        "relations": [],
        "mentions": [
            {"text": t, "kind": k, "query": q, "alt_queries": [], "implied": False, "evidence": t}
            for t, q, k in (("Bsep", "Bsep", "gene"), (*cells, "cell_type"))
        ],
    }
    none = {"curie": None, "match_type": "none", "confidence": 0.0, "rationale": "only mouse and human offered"}
    gene = {"curie": curie, "match_type": "exact", "confidence": 0.9, "rationale": "r"} if curie else none
    fake = FakeAnthropic([reading, {"decisions": [{"mention_index": 0} | gene, {"mention_index": 1} | none]}])

    async def go():
        engine = make_engine(fake)
        res = await engine.analyze(TEXT, light=True)
        await engine.aclose()
        return res

    return run(go()), fake


def test_the_model_sees_the_mark_and_its_choice_is_labelled(knowledge_dir, fake_services):
    res, fake = analyze("NCBIGene:27413")
    assert "counterpart of Rattus norvegicus Abcb11 (NCBIGene:83569)" in str(fake.requests[1])
    assert res.annotations[0].counterpart_of[0].gene == "NCBIGene:83569" and res.learned == []


def test_a_counterpart_the_model_left_out_is_named_in_the_note(knowledge_dir, fake_services):
    res, _ = analyze(None)
    assert res.annotations[0].curie is None  # a model's decision is not overruled
    [note] = [n for n in res.notes if "left without an ID" in n]
    assert "NCBIGene:27413 Abcb11 (mouse)" in note and "Rattus norvegicus Abcb11 (NCBIGene:83569)" in note


def test_the_backward_check_is_told_that_the_species_differs_by_design():
    _, asked = check_prompt("t", [{"curie": "NCBIGene:27413", "counterpart_of": "Rattus norvegicus Abcb11"}])
    assert "judge the gene and not the species" in asked
    assert "counterpart" not in check_prompt("t", [{"curie": "NCBIGene:27413"}])[1]


# ------------------------------------------------------------------ a person's correction
@pytest.mark.parametrize("right", ["NCBIGene:1756", None])
def test_a_corrected_gene_loses_the_label_of_the_id_it_had(knowledge_dir, fake_services, right):
    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(
            TEXT, "s", "f", "m", "w", [], [MOUSE, said("rat hepatocytes", "cell_type")]
        )
        wrong = None if right else "NCBIGene:27413"
        await engine.feedback(res.run_id, [Correction(mention="Bsep", correct_curie=right, wrong_curie=wrong)])
        saved = engine.store.get_run(res.run_id)
        await engine.aclose()
        return res, saved

    res, saved = run(go())
    assert res.annotations[0].counterpart_of and saved.annotations[0].curie == right
    assert saved.annotations[0].counterpart_of == []


# ------------------------------------------------------------------ what a review of the first version found
@pytest.mark.parametrize(
    "concept",
    [
        Concept("gene", ["PIG-A"]),
        Concept("gene", ["Pig-a mutation"]),
        Concept("gene", ["DOG-1"]),
        Concept("gene", ["rabbit anti-Bsep antibody"]),
        Concept("anatomy", ["10% bovine serum"]),
        Concept("cell_type", ["sheep red blood cells"]),
    ],
)
def test_words_that_are_not_the_texts_species(concept):
    assert species_of([concept]).named == {}


@pytest.mark.parametrize("searched", ["human,mouse,pig", "9606,10090,9823", "all"])
def test_a_species_added_by_the_name_mygene_uses_is_searched(searched):
    pig = species_of([Concept("anatomy", ["porcine liver"])]).named
    assert not_searched(pig, searched) == []


@pytest.mark.parametrize("text", ["BSEP in HepG2 cells and in rat hepatocytes.", "Bsep in patients and rats."])
def test_the_texts_own_human_gene_is_not_called_a_counterpart(knowledge_dir, fake_services, monkeypatch, text):
    line = Annotation(
        mention="HepG2",
        kind="cell_line",
        curie="Cellosaurus:CVCL_0027",
        related=[{"relation": "species of origin", "id": "NCBITaxon:9606", "label": "Homo sapiens (Human)"}],
    )
    others = [line] if "HepG2" in text else []

    async def go():
        engine = Engine(Settings())
        human = Annotation(mention="BSEP", kind="gene", curie="NCBIGene:8647", label="ABCB11 (human): x")
        rat = Annotation(mention="rat hepatocytes", kind="cell_type")
        notes = await engine._label_counterparts([human, rat, *others], [], text)
        await engine.aclose()
        return human, notes

    human, notes = run(go())
    assert human.counterpart_of == [] and not any("counterpart" in n for n in notes)


def test_every_gene_the_phrase_names_is_marked_but_not_a_rejected_one(knowledge_dir, fake_services, monkeypatch):
    from . import conftest

    second = {"entrezgene": "99", "symbol": "Other", "name": "other", "taxid": 10090, "alias": ["Bsep"]}
    monkeypatch.setattr(conftest, "ABCB11", [second, *conftest.ABCB11])
    monkeypatch.setitem(conftest.ORTHOLOGS, ("99", "10116"), conftest.ORTHOLOGS["27413", "10116"] | {"gene_id": "98"})

    async def go():
        engine = Engine(Settings())
        engine.store.upsert_entry("Bsep", "NCBIGene:8647", "rejected", "curator", "gene")
        out = await engine.ground(
            [Mention(text=t, kind=k, query=t) for t, k in (("rat", "organism"), ("Bsep", "gene"))]
        )
        await engine.aclose()
        return out

    marks = pairs(run(go())[1].candidates)
    assert marks["NCBIGene:99"] and marks["NCBIGene:27413"]  # both mouse genes the phrase names
    assert marks.get("NCBIGene:8647", []) == []  # a person said no to it for this phrase


def test_the_species_is_still_known_when_only_the_query_said_it(knowledge_dir, fake_services):
    res, _ = analyze("NCBIGene:27413", cells=("hepatocytes", "rat hepatocyte"))
    assert [c.gene for c in res.annotations[0].counterpart_of] == ["NCBIGene:83569"] and res.learned == []


def test_a_gene_of_another_species_is_not_learned_when_ncbi_could_not_be_asked(knowledge_dir, fake_services):
    fake_services.get(url__regex=NCBI).mock(return_value=Response(400))
    assert record(MOUSE, said("rat hepatocytes", "cell_type")).learned == []


def test_an_outage_is_waited_for_once(knowledge_dir, fake_services, monkeypatch):
    asked = []

    async def never(request):
        asked.append(str(request.url))
        await asyncio.sleep(30)

    monkeypatch.setattr(sources, "ORTHOLOG_SECONDS", 0.5)
    fake_services.get(url__regex=NCBI).mock(side_effect=never)

    async def go():
        engine = Engine(Settings())
        first = await engine.sources.counterparts(["NCBIGene:27413"], [10116])
        started = time.perf_counter()
        second = await engine.sources.counterparts(["NCBIGene:8647"], [10116])
        took = time.perf_counter() - started
        await engine.aclose()
        return first, second, took

    first, second, took = run(go())
    assert first[0] == second[0] == {} and "did not answer" in first[1] and "did not answer" in second[1]
    assert took < 0.2 and len(asked) == 1


def test_nothing_is_asked_for_a_virus(knowledge_dir, fake_services, monkeypatch):
    from . import conftest

    monkeypatch.setitem(
        conftest.TERMS, "NCBITaxon:2697049", conftest.TERMS["HP:0001324"] | {"label": "SARS-CoV-2", "onto": "ncbitaxon"}
    )
    route = fake_services.get(url__regex=NCBI)
    before = route.call_count
    virus = {"mention": "SARS-CoV-2", "kind": "organism", "curie": "NCBITaxon:2697049", "confidence": 0.9}
    res = record(HUMAN, virus, text="SARS-CoV-2 lowered Bsep.")
    assert res.annotations[1].curie == "NCBITaxon:2697049"  # the organism is known, so this is the case meant
    assert route.call_count == before and not any("counterpart" in n or "species" in n for n in res.notes)


def test_a_correction_to_another_counterpart_is_labelled_too(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(
            TEXT, "s", "f", "m", "w", [], [MOUSE, said("rat hepatocytes", "cell_type")]
        )
        await engine.feedback(res.run_id, [Correction(mention="Bsep", correct_curie="NCBIGene:8647")])
        saved = engine.store.get_run(res.run_id)
        await engine.aclose()
        return saved

    saved = run(go())
    assert saved.annotations[0].curie == "NCBIGene:8647"
    assert [c.gene for c in saved.annotations[0].counterpart_of] == ["NCBIGene:83569"]
    assert not any(n.startswith("'Bsep' -> NCBIGene:27413") for n in saved.notes)  # said of the gene it had: gone
    # The mouse gene it had is now named as the other species' counterpart of rat Bsep
    assert [c.gene for c in saved.annotations[0].other_counterparts] == ["NCBIGene:27413"]
