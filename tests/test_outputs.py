"""Every MCP tool publishes an output schema (outputs.py). Call each one and check its answer passes through that
schema unchanged: the schema must describe the answer, never reject or trim it."""

from __future__ import annotations

import asyncio
import inspect
import json

from biogrounder import checks
from biogrounder.config import Settings
from biogrounder.mcp_server import ChosenAnnotation, ExampleAnnotationIn, TermQuery, build_server
from biogrounder.models import Correction, SupportVerdict

from .conftest import FakeAnthropic
from .test_core import CHOICE, READING, make_engine

TEXT = "Duchenne muscular dystrophy, caused by mutations in DMD, gives proximal muscle weakness."


def _json(value):
    return json.loads(json.dumps(value, default=str))


def _checker(server, seen: set[str]):
    tm = server._tool_manager

    async def call(tool_name, **args):
        tool = tm.get_tool(tool_name)
        result = tool.fn(**args)
        if inspect.isawaitable(result):
            result = await result
        assert tool.output_schema, f"{tool_name} has no output schema"
        out = tool.fn_metadata.convert_result(result)  # validates against the schema, as a real call does
        assert out.structured_content == _json(result), f"{tool_name}: the schema changed the answer"
        seen.add(tool_name)
        return result

    return call


def test_every_tool_answer_passes_through_its_schema_unchanged(knowledge_dir, fake_services):
    server = build_server(Settings())
    seen: set[str] = set()
    call = _checker(server, seen)

    async def go():
        await call("status")
        await call("what_does_this_refer_to", text=TEXT)
        await call("identify_ids", text="OMIM 310200 and CAS 60-18-4, HGNC:2928")
        run = await call(
            "record_analysis",
            text=TEXT,
            summary="s",
            function="f",
            mechanism="m",
            why="w",
            annotations=[
                ChosenAnnotation(
                    mention="Duchenne muscular dystrophy", kind="disease", curie="MONDO:0010679", confidence=0.9
                ),
                ChosenAnnotation(mention="DMD", kind="gene", curie="NCBIGene:1756", confidence=0.9),
                ChosenAnnotation(
                    mention="proximal muscle weakness", kind="phenotype", curie="HP:0003701", confidence=0.9
                ),
            ],
        )
        rid = run["run_id"]
        await call("find_literature_connections", run_id=rid)
        await call("find_literature_connections")
        await call("find_literature_neighbours", curie="MONDO:0010679", target_kind="chemical")
        scan = await call("scan_text_with_sources", text=TEXT, wait_seconds=0)
        if scan.get("scan_id"):
            await call("get_scan_result", scan_id=scan["scan_id"], wait_seconds=5)
        await call("scan_text_with_sources", text=TEXT, wait_seconds=10)
        await call("analyze_text", text=TEXT)
        await call("get_learning_context", text=TEXT)
        await call("ground_terms", terms=[TermQuery(text="DMD", kind="gene")])
        await call("lookup_term", curie="MONDO:0010679")
        await call("lookup_term", curie="NCBIGene:1756")
        await call("list_sources")
        await call("ask_source", source="mydisease", query="Duchenne", kind="disease")
        await call("request_api_key", source="bioportal")
        await call("crosswalk_term", curie="MONDO:0010679")
        await call("check_support", run_id=rid)
        fits = SupportVerdict(
            curie="MONDO:0010679", relation="exact", evidence_span="Duchenne muscular dystrophy", explanation="e"
        )
        await call("record_check", run_id=rid, verdicts=[fits])
        await call("record_check", run_id="no-such-run", verdicts=[])
        await call("complete_run_from_scan", run_id=rid, wait_seconds=5)
        await call("complete_run_from_scan", run_id="no-such-run")
        await call("retry_failed_lookups", run_id=rid, wait_seconds=0)
        await call("retry_failed_lookups", run_id="no-such-run")
        await call("scan_many_texts", texts=[TEXT, "Nothing here is a gene."], wait_seconds=5)
        await call("scan_many_texts", texts=[" "])
        await call("check_consistency", run_id=rid)
        await call("get_test_cases")
        await call("score_answer", example_id="duchenne-dystrophin", run_id=rid)
        await call("validate_knowledge", live=False)
        await call("list_tests")
        await call("read_test", name="test_core.py")
        await call("get_run", run_id=rid)
        await call("export_run_kgx", run_id=rid)
        await call("export_run_phenopacket", run_id=rid)
        await call("export_run_omop", run_id=rid)
        await call("list_runs")
        await call("learn_term", phrase="DMD dystrophy", curie="MONDO:0010679", note="n")
        await call("lookup_dictionary", phrase="DMD dystrophy")
        await call(
            "refine_feedback",
            corrections=[Correction(mention="DMD", correct_curie="NCBIGene:1756", wrong_curie="NCBIGene:4000")],
            run_id=rid,
        )
        await call("refine_confirm_run", run_id=rid)
        ex = await call("refine_promote_to_example", run_id=rid, title="tmp shape run")
        await call(
            "refine_add_example",
            title="tmp shape",
            text=TEXT,
            annotations=[ExampleAnnotationIn(mention="DMD", curie="NCBIGene:1756")],
        )
        await call("refine_update_example", example_id=ex["id"], changes={"notes": "x"})
        await call("refine_list_examples")
        await call("refine_get_example", example_id=ex["id"])
        await call("refine_delete_example", example_id=ex["id"])
        g = await call("refine_add_guideline", text="A rule.")
        await call("refine_list_guidelines")
        await call("refine_remove_guideline", guideline_id=g["id"])
        await call("refine_list_dictionary")
        await call("refine_review_entry", phrase="DMD dystrophy", curie="MONDO:0010679", verdict="confirmed")
        await call("refine_remove_entry", phrase="DMD dystrophy", curie="MONDO:0010679")
        await call("refine_update_source", source="uniprot", notes="x")
        await call("refine_evaluate")
        await call("run_benchmark", corpus="nope")
        await call("run_tests", selection=["test_nope.py"])
        await call("propose_change", proposal=checks.Proposal(kind="other", title="t", problem="p"))
        await call("list_proposals")
        await call("share_improvements", by="test")

    asyncio.run(go())
    every = {t.name for t in asyncio.run(server.list_tools())}
    assert every - seen == set(), f"tools not exercised here: {sorted(every - seen)}"


def test_answers_from_a_server_side_model_pass_through_their_schemas(knowledge_dir, fake_services):
    fake = FakeAnthropic([READING, CHOICE, READING, CHOICE])
    engine = make_engine(fake)
    server = build_server(Settings(), engine=lambda: engine)
    call = _checker(server, set())
    text = "Loss of dystrophin at the sarcolemma causes Duchenne muscular dystrophy."

    async def go():
        res = await call("analyze_text", text=text)
        assert res["run_id"] and res["references"]
        ans = await call("what_does_this_refer_to", text=text)
        assert ans["run_id"] and ans["answer"]
        await engine.aclose()

    asyncio.run(go())


def test_edge_answers_pass_through_their_schemas(knowledge_dir, fake_services):
    """Answers off the happy path: nothing chosen (precision is None), a term the text does not support,
    and no text annotator active (outside_scan is a sentence, not a scan)."""
    src = (knowledge_dir / "sources.yaml").read_text(encoding="utf-8")
    off = "adapter: pubtator_text\n    enabled: false"
    src = src.replace("adapter: pubtator_text\n    enabled: true", off)
    assert off in src
    (knowledge_dir / "sources.yaml").write_text(src, encoding="utf-8")
    server = build_server(Settings())
    call = _checker(server, set())

    async def go():
        empty = await call("score_answer", example_id="duchenne-dystrophin", curies=[])
        run = await call(
            "record_analysis",
            text="Duchenne muscular dystrophy.",
            summary="s",
            function="f",
            mechanism="m",
            why="w",
            annotations=[
                ChosenAnnotation(
                    mention="Duchenne muscular dystrophy", kind="disease", curie="MONDO:0010679", confidence=0.9
                ),
                ChosenAnnotation(
                    mention="proximal muscle weakness", kind="phenotype", curie="HP:0003701", confidence=0.9
                ),
            ],
        )
        unsupported = await call("score_answer", example_id="duchenne-dystrophin", run_id=run["run_id"])
        refer = await call("what_does_this_refer_to", text=TEXT)
        return empty, unsupported, refer

    empty, unsupported, refer = asyncio.run(go())
    assert empty["precision"] is None
    assert unsupported["unsupported_by_text"] == ["HP:0003701"]
    assert refer["outside_scan"] == "no text annotator active"
