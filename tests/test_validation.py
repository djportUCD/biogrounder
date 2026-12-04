"""Validation both ways: is each chosen term supported by the text (word for word, and read back for a
model to judge), is each ID current (obsolete ones replaced), and how good is an answer against a worked
example: what must be found, what must not, and how near the misses were. Plus the knowledge-file checks
CI runs on pull requests, the test listing an AI can read, and change proposals that go to people."""

from __future__ import annotations

import asyncio
import json
from urllib.parse import parse_qs, urlparse

from httpx import Response

from description_to_ontology_plus_mcp import checks
from description_to_ontology_plus_mcp.config import Settings
from description_to_ontology_plus_mcp.models import Annotation, Example, ExpectedAnnotation, ForbiddenAnnotation
from description_to_ontology_plus_mcp.pipeline import Engine
from description_to_ontology_plus_mcp.validation import score_example, summarize, text_support


def run(coro):
    return asyncio.run(coro)


TEXT = "Boys with Duchenne muscular dystrophy have proximal weakness; no cardiomyopathy was seen."


def ann(curie, mention="", xrefs=(), support=None, label=None):
    return Annotation(
        mention=mention or curie, kind="other", curie=curie, xrefs=list(xrefs), text_support=support, label=label
    )


# ------------------------------------------------------------------ word-for-word support
def test_text_support_is_word_for_word():
    assert text_support(TEXT, "Duchenne muscular dystrophy", [], "", False) == "label"
    assert text_support(TEXT, "DMD", ["Duchenne muscular dystrophy"], "", False) == "synonym"
    assert text_support(TEXT, "Proximal muscle weakness", [], "proximal weakness", False) == "quote"
    assert text_support(TEXT, "Muscle weakness", [], "severe weakness of the arms", False) == "none"  # invented quote
    assert text_support(TEXT, "Muscle weakness", [], "", True) == "implied"
    assert text_support("The mice are obese", "OB", [], "", False) == "none"  # whole words only, not inside 'obese'
    assert text_support("Lep ob/ob mice", "OB", [], "", False) == "label"


# ------------------------------------------------------------------ scoring: present, absent, near
EXAMPLE = Example(
    id="dmd-boys",
    title="DMD",
    text=TEXT,
    annotations=[
        ExpectedAnnotation(mention="Duchenne muscular dystrophy", curie="MONDO:0010679", kind="disease"),
        ExpectedAnnotation(mention="proximal weakness", curie="HP:0003701", kind="phenotype"),
        ExpectedAnnotation(mention="boys", curie="NCBITaxon:9606", kind="organism", acceptable=["NCBITaxon:9605"]),
    ],
    forbidden=[
        ForbiddenAnnotation(curie="MONDO:1010199", reason="the animal form; these are boys"),
        ForbiddenAnnotation(mention="cardiomyopathy", reason="negated: no cardiomyopathy was seen"),
    ],
)


def test_score_counts_equivalents_acceptable_and_forbidden():
    answer = [
        ann("DOID:11723", xrefs=["MONDO:0010679"]),  # the DO equivalent counts as finding the MONDO term
        ann("NCBITaxon:9605"),  # an accepted alternative
        ann("MONDO:1010199"),  # forbidden look-alike
        ann("HP:0001638", mention="cardiomyopathy"),  # a negated finding that must stay ungrounded
        ann("HP:0001324", support="none"),  # a near miss for HP:0003701, unsupported by the text
    ]
    ancestors = {"HP:0003701": {"HP:0001324", "HP:0003011"}, "HP:0001324": {"HP:0003011"}}
    parents = {"HP:0003701": {"HP:0001324"}, "HP:0001324": {"HP:0003011"}}
    row = score_example(EXAMPLE, answer, ancestors, parents)
    assert {f["expected"] for f in row["found"]} == {"MONDO:0010679", "NCBITaxon:9606"}
    assert [m["curie"] for m in row["missed"]] == ["HP:0003701"]
    assert {f.get("curie") or f.get("mention") for f in row["forbidden_found"]} == {"MONDO:1010199", "cardiomyopathy"}
    assert row["near_misses"] == [
        {"expected": "HP:0003701", "label": "", "chosen": "HP:0001324", "chosen_is": "broader"}
    ]
    assert row["unsupported_by_text"] == ["HP:0001324"] and not row["passed"]
    total = summarize([row, {"example": "broken", "error": "model unavailable"}])
    assert total["errors"] == 1 and total["recall"] == round(2 / 3, 3)
    assert total["lenient_recall"] == round(2.5 / 3, 3) and total["forbidden_found"] == 2
    assert total["recall_by_kind"] == {"disease": 1.0, "organism": 1.0, "phenotype": 0.0}


def test_an_example_with_no_terms_expects_nothing():
    nothing = Example(id="weather", title="not biology", text="It rained on Tuesday.")
    assert score_example(nothing, [])["passed"]
    row = score_example(nothing, [ann("HP:0001324")])
    assert row["fp"] == 1 and row["precision"] == 0.0


# ------------------------------------------------------------------ the pipeline's own checks
def test_obsolete_ids_are_replaced_and_unsupported_terms_flagged(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(
            "Dystrophin sits at the sarcolemma.",
            "",
            "",
            "",
            "",
            [],
            [
                {
                    "mention": "sarcolemma",
                    "kind": "cellular_component",
                    "curie": "GO:0005636",
                    "confidence": 0.9,
                    "evidence": "the sarcolemma",
                },
                {
                    "mention": "weakness",
                    "kind": "phenotype",
                    "curie": "HP:0001324",
                    "confidence": 0.9,
                    "evidence": "the arms are weak",
                },
            ],
        )
        await engine.aclose()
        return res

    res = run(go())
    sarco, weak = res.annotations
    assert sarco.curie == "GO:0042383" and sarco.id_check == "replaced" and sarco.text_support == "label"
    assert "replaced by GO:0042383" in sarco.rationale
    assert weak.id_check == "valid" and weak.text_support == "none"
    assert any("neither its label" in r for r in res.review_reasons) and res.status == "needs_review"


def test_score_answer_uses_the_hierarchy_for_near_misses(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        engine.store.save_example(EXAMPLE.model_copy(update={"id": "dmd-boys"}))
        row = await engine.score_answer("dmd-boys", curies=["MONDO:0010679", "HP:0001324"])
        cases = engine.test_cases()
        await engine.aclose()
        return row, cases

    row, cases = run(go())
    assert row["near_misses"][0]["chosen_is"] == "broader" and row["half_credit"] == 0.5
    assert {"example_id": "dmd-boys", "title": "DMD", "text": TEXT} in cases
    assert all("annotations" not in c for c in cases)  # questions only, no answers


def test_check_support_backward_with_a_model(knowledge_dir, fake_services, monkeypatch):
    """The backward check: terms are read back from the ontology and judged; a quote not in the text is overruled."""
    verdicts = {
        "verdicts": [
            {
                "curie": "MONDO:0010679",
                "relation": "exact",
                "evidence_span": "Duchenne muscular dystrophy",
                "explanation": "named",
            },
            {
                "curie": "HP:0001324",
                "relation": "exact",
                "evidence_span": "severe weakness of the arms",
                "explanation": "?",
            },
        ]
    }
    bodies = []

    def chat(request):
        bodies.append(json.loads(request.content))
        return Response(
            200,
            json={
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(verdicts)},
                    }
                ]
            },
        )

    fake_services.get("http://localhost:11434/v1/models").mock(
        return_value=Response(200, json={"data": [{"id": "llama-test"}]})
    )
    fake_services.post("http://localhost:11434/v1/chat/completions").mock(side_effect=chat)
    monkeypatch.setenv("DESCRIPTION_TO_ONTOLOGY_BRAIN", "ollama")

    async def go():
        engine = Engine(Settings())
        res = await engine.check_support(text=TEXT, curies=["MONDO:0010679", "HP:0001324"])
        await engine.aclose()
        return res

    res = run(go())
    assert [v["relation"] for v in res["verdicts"]] == ["exact", "unsupported"]
    assert "not in the text" in res["flagged"][0]["explanation"]
    prompt = bodies[0]["messages"][-1]["content"]
    assert "Duchenne muscular dystrophy" in prompt and "rapidly progressive muscle weakness" in prompt  # the definition
    assert "HP:0003011" in prompt  # its parent, read back from the ontology


def test_check_support_in_client_mode_hands_back_the_terms(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        res = await engine.check_support(text=TEXT, curies=["HP:0001324"])
        await engine.aclose()
        return res

    res = run(go())
    assert res["checked_by"] is None and res["terms"][0]["label"] == "Muscle weakness"
    assert "Judge each term" in res["instructions"]


# ------------------------------------------------------------------ knowledge files, tests, proposals
def test_the_shipped_knowledge_files_pass(knowledge_dir):
    res = checks.check_files(knowledge_dir)
    assert res["errors"] == []


def test_knowledge_check_catches_typos_and_contradictions(knowledge_dir, fake_services):
    (knowledge_dir / "examples" / "bad.yaml").write_text(
        "id: bad\ntitle: Bad\ntext: Duchenne muscular dystrophy.\n"
        "annotations:\n- {mention: Duchenne muscular dystrophy, curie: MONDO:0010679, label: DMD disease}\n"
        "- {mention: weak, curie: HP:9999999}\n"
        "forbiden:\n- {curie: MONDO:1010199}\n"
        "forbidden:\n- {curie: MONDO:0010679, reason: oops}\n",
        encoding="utf-8",
    )

    async def go():
        engine = Engine(Settings())
        res = await checks.validate_knowledge(engine)
        await engine.aclose()
        return res

    res = run(go())
    text = "\n".join(res["errors"])
    assert not res["ok"]
    assert "unknown field 'forbiden'" in text
    assert "MONDO:0010679 is both expected and forbidden" in text
    assert "HP:9999999: does not exist" in text
    assert any("LABEL_DIFFERS" in w and "DMD disease" in w for w in res["warnings"])


def test_tests_are_listed_and_readable():
    listing = checks.list_tests()
    assert listing["available"]
    names = {f["file"] for f in listing["files"]}
    assert {"test_validation.py", "test_core.py", "test_live.py"} <= names
    me = next(f for f in listing["files"] if f["file"] == "test_validation.py")
    assert "Validation both ways" in me["about"]
    src = checks.read_test("test_validation.py::test_tests_are_listed_and_readable")["source"]
    assert src.startswith("def test_tests_are_listed_and_readable")
    for bad in ("../pyproject.toml", "test_nothing.py"):
        try:
            checks.read_test(bad)
        except KeyError:
            continue
        raise AssertionError(f"{bad} should be refused")


def test_a_proposal_is_saved_and_linked_never_sent(knowledge_dir):
    p = checks.Proposal(
        kind="example",
        title="Mouse obesity should be MP, not HP",
        problem="Run abc grounded 'obese' in a mouse text to HP:0001513.",
        diagnosis="The choose step ignored the mouse-phenotypes-mp guideline.",
        change="id: ob-mouse\ntitle: ob mouse\ntext: Obese ob/ob mice.\n"
        "annotations:\n- {mention: obese, curie: MP:0001261}\n"
        "forbidden:\n- {curie: HP:0001513, reason: human phenotype term in a mouse text}\n",
        evidence=["run abc"],
    )
    res = checks.propose_change(knowledge_dir, p, "someone/fork")
    assert res["format_problems"] == []
    saved = knowledge_dir / "proposals" / res["saved"].replace("\\", "/").rsplit("/", 1)[-1]
    assert saved.exists() and "MP:0001261" in saved.read_text(encoding="utf-8")
    url = urlparse(res["submit_url"])
    q = parse_qs(url.query)
    assert url.netloc == "github.com" and url.path == "/someone/fork/issues/new"
    assert q["labels"] == ["gold-example"] and q["title"] == ["[example] Mouse obesity should be MP, not HP"]
    assert q["template"] == ["proposal.yml"] and "HP:0001513" in q["problem"][0] and "MP:0001261" in q["change"][0]
    assert "Please review" in q["evidence"][0] and "Nothing has been sent" in res["next"]
    form = (checks.REPO_ROOT / ".github/ISSUE_TEMPLATE/proposal.yml").read_text(encoding="utf-8")
    assert all(f"id: {k}" in form for k in ("problem", "diagnosis", "change", "evidence"))  # the link fills real fields
    long = checks.propose_change(knowledge_dir, p.model_copy(update={"change": "x" * 20000}), "someone/fork")
    assert (
        len(long["submit_url"]) < 16000
        and "attach that file" in parse_qs(urlparse(long["submit_url"]).query)["change"][0]
    )
    bad = checks.propose_change(knowledge_dir, p.model_copy(update={"change": "annotations: [oops"}), "someone/fork")
    assert bad["format_problems"] and len(checks.list_proposals(knowledge_dir)) == 3


def test_the_committed_json_schemas_are_current():
    """schemas/*.json are generated from the models (`description-to-ontology-plus-mcp schemas`); keep them in step."""
    for name, schema in checks.json_schemas().items():
        committed = json.loads((checks.REPO_ROOT / "schemas" / f"{name}.schema.json").read_text(encoding="utf-8"))
        assert committed == schema, (
            f"schemas/{name}.schema.json is stale: run `description-to-ontology-plus-mcp schemas`"
        )


# ------------------------------------------------------------------ Monarch: similarity and consistency
def test_a_cross_species_near_miss_is_recognised_by_semantic_similarity(knowledge_dir, fake_services):
    """MP:0000747 (mouse) for HP:0003701 (human): no shared hierarchy, but close by Monarch semsim."""

    async def go():
        engine = Engine(Settings())
        engine.store.save_example(EXAMPLE.model_copy(update={"id": "dmd-boys"}))
        row = await engine.score_answer("dmd-boys", curies=["MONDO:0010679", "MP:0000747", "HP:0001513"])
        await engine.aclose()
        return row

    row = run(go())
    assert row["near_misses"] == [
        {"expected": "HP:0003701", "label": "", "chosen": "MP:0000747", "chosen_is": "similar", "similarity": 0.62}
    ]
    assert row["half_credit"] == 0  # similar is reported, not credited
    assert next(e for e in row["extra"] if e["curie"] == "HP:0001513")["near"] is None  # 0.21: unrelated


def test_consistency_between_grounded_terms(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        res = await engine.check_consistency(
            curies=[
                "MONDO:0010679",
                "HP:0001324",
                "HP:0003701",
                "HP:0001513",
                "NCBIGene:1756",
                "GO:0003779",
                "GO:0006096",
                "MAXO:0000011",
                "MAXO:0000999",
            ]
        )
        await engine.aclose()
        return res

    res = run(go())
    [disease] = res["phenotypes_vs_disease"]
    assert disease["term"] == "MONDO:0010679" and disease["verdict"] == "fits"
    assert disease["curated_phenotypes"] == 3 and disease["phenotypes_matched"] == "2/3"
    match = {m["phenotype"]: (m["closest"], m["match"]) for m in disease["matches"]}
    assert match == {
        "HP:0003701": ("HP:0003701", "exact"),
        "HP:0001324": ("HP:0003701", "close"),
        "HP:0001513": (match["HP:0001513"][0], "none"),
    }  # obesity is not part of Duchenne
    [gene] = res["phenotypes_vs_gene"]
    assert gene["term"] == "NCBIGene:1756" and gene["via"] == "HGNC:2928"  # compared through its HGNC ID
    assert gene["verdict"] == "fits"
    assert res["best_fitting_diseases"][0]["id"] == "MONDO:0010679"  # context only
    claims = {c["go"]: c["verdict"] for c in res["gene_function"]}
    assert claims["GO:0003779"] == "annotated" and claims["GO:0006096"] == "curators say NOT"
    actions = {t["action"]: t["verdict"] for t in res["medical_actions"]}
    assert actions == {"MAXO:0000011": "curated: treats", "MAXO:0000999": "not curated for this disease"}
    assert "not proof" in res["how_to_read"]


def test_new_kinds_search_their_ontologies(knowledge_dir):
    from description_to_ontology_plus_mcp.knowledge import KnowledgeStore

    store = KnowledgeStore(knowledge_dir)
    assert store.ontologies_for("medical_action") == ["maxo"]
    assert store.ontologies_for("genotype") == ["geno"]
    assert store.ontologies_for("chromosome") == ["chr"]


def test_a_run_exports_as_a_kgx_graph_with_provenance(knowledge_dir, fake_services):
    from description_to_ontology_plus_mcp.export import as_jsonl, run_to_kgx
    from description_to_ontology_plus_mcp.models import Relation

    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(
            "Loss of DMD causes Duchenne muscular dystrophy.",
            "",
            "",
            "",
            "",
            [
                Relation(
                    subject="DMD",
                    predicate="causes",
                    object="Duchenne muscular dystrophy",
                    evidence="Loss of DMD causes",
                )
            ],
            [
                {
                    "mention": "Duchenne muscular dystrophy",
                    "kind": "disease",
                    "curie": "MONDO:0010679",
                    "confidence": 0.95,
                },
                {"mention": "DMD", "kind": "gene", "curie": "NCBIGene:1756", "confidence": 0.95},
            ],
        )
        await engine.aclose()
        return res

    graph = run_to_kgx(run(go()))
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert nodes["MONDO:0010679"]["category"] == ["biolink:Disease"] and nodes["NCBIGene:1756"]["category"] == [
        "biolink:Gene"
    ]
    edges = {(e["subject"], e["predicate"], e["object"]): e for e in graph["edges"]}
    curated = edges[("HGNC:2928", "biolink:causes", "MONDO:0010679")]
    assert curated["agent_type"] == "manual_agent" and curated["knowledge_level"] == "knowledge_assertion"
    action = edges[("MAXO:0000011", "biolink:treats_or_applied_or_studied_to_treat", "MONDO:0010679")]
    assert action["publications"] == ["PMID:20301468"]
    read = edges[("NCBIGene:1756", "biolink:related_to", "MONDO:0010679")]
    assert read["ai_generated"] and read["knowledge_level"] == "prediction" and read["original_predicate"] == "causes"
    assert all(json.loads(line) for line in as_jsonl(graph["edges"]).splitlines())
