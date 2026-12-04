from __future__ import annotations

import asyncio
import inspect

from fastapi.testclient import TestClient

from description_to_ontology_plus_mcp.api import create_app
from description_to_ontology_plus_mcp.config import Settings
from description_to_ontology_plus_mcp.mcp_server import build_server


def _tool_names(server) -> set[str]:
    tools = server.list_tools()
    if inspect.isawaitable(tools):
        tools = asyncio.run(tools)
    return {t.name for t in tools}


def test_mcp_has_both_routes(knowledge_dir):
    names = _tool_names(build_server(Settings()))
    assert {
        "analyze_text",
        "ground_terms",
        "record_analysis",
        "lookup_term",
        "learn_term",
        "lookup_dictionary",
    } <= names
    assert {
        "refine_feedback",
        "refine_add_example",
        "refine_evaluate",
        "refine_list_dictionary",
        "refine_review_entry",
    } <= names
    assert {"list_sources", "ask_source", "scan_text_with_sources", "request_api_key", "refine_update_source"} <= names
    assert {
        "what_does_this_refer_to",
        "identify_ids",
        "find_literature_connections",
        "find_literature_neighbours",
        "get_scan_result",
    } <= names
    instructions = build_server(Settings()).instructions or ""
    assert instructions.startswith("THE QUESTION THIS SERVER ANSWERS")


def test_mcp_route_gating(knowledge_dir):
    s = Settings()
    s.routes = ("analyze",)
    names = _tool_names(build_server(s))
    assert "ground_terms" in names
    assert not any(n.startswith("refine_") for n in names)


def test_rest_ground_and_status(knowledge_dir, fake_services):
    with TestClient(create_app(Settings())) as client:
        assert client.get("/status").json()["brain"] == "client"
        r = client.post("/ground", json={"terms": [{"text": "sarcolemma", "kind": "cellular_component"}]})
        assert r.status_code == 200
        assert r.json()["results"][0]["candidates"][0]["curie"] == "GO:0042383"
        # No brain configured: analyze explains how to proceed instead of failing obscurely.
        r = client.post("/analyze", json={"text": "x"})
        assert r.status_code == 503 and "client" in r.json()["detail"]


def test_rest_front_door_identify_and_connections(knowledge_dir, fake_services):
    with TestClient(create_app(Settings())) as client:
        r = client.post("/identify", json={"text": "OMIM 310200 and CAS 60-18-4"})
        assert [i["refers_to"]["curie"] for i in r.json()["identifiers"]] == ["MONDO:0010679", "CHEBI:17895"]
        r = client.post("/refer", json={"text": "Duchenne muscular dystrophy (OMIM 310200)"})
        assert r.status_code == 200 and r.json()["mode"].startswith("client")
        scan_id = r.json()["outside_scan"]["scan_id"]
        assert client.get(f"/sources/scan/{scan_id}", params={"wait_seconds": 5}).json()["status"] == "done"
        assert client.get("/sources/scan/nope").status_code == 404
        r = client.post("/connections", json={"curies": ["NCBIGene:1756", "MONDO:0010679"]})
        assert r.json()["connections"][0]["relation"] == "cause"
        assert client.post("/connections", json={}).status_code == 422


def test_rest_refine_requires_token_when_set(knowledge_dir, fake_services):
    s = Settings()
    s.admin_token = "secret"
    with TestClient(create_app(s)) as client:
        assert client.get("/refine/guidelines").status_code == 401
        ok = client.get("/refine/guidelines", headers={"Authorization": "Bearer secret"})
        assert ok.status_code == 200 and ok.json()["guidelines"]
