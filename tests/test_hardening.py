"""Failure modes: an outage must never look like "no such term", proposals stay in their folder, HTTP guards
refuse what they should (and only that), and big curated profiles are compared in full."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from description_to_ontology_plus_mcp import checks, cli
from description_to_ontology_plus_mcp.api import create_app
from description_to_ontology_plus_mcp.config import Settings
from description_to_ontology_plus_mcp.mcp_server import TOOL_ANNOTATIONS
from description_to_ontology_plus_mcp.models import Example, ExpectedAnnotation
from description_to_ontology_plus_mcp.pipeline import Engine
from description_to_ontology_plus_mcp.sources import SourceError
from description_to_ontology_plus_mcp.validation import score_example

from .test_validation import ann


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ outages are not "not found"
def test_an_outage_keeps_the_id_unverified_for_review(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())

        async def down(curie):
            raise httpx.ConnectError("service down")

        engine.sources.resolve = down
        engine.genes.get = down
        res = await engine.record_client_analysis(
            "Duchenne muscular dystrophy, caused by DMD.",
            "",
            "",
            "",
            "",
            [],
            [
                {"mention": "Duchenne muscular dystrophy", "kind": "disease", "curie": "MONDO:0010679"},
                {"mention": "DMD", "kind": "gene", "curie": "NCBIGene:1756"},
            ],
        )
        learned = await engine.learn_term("DMD", "MONDO:0010679")
        await engine.aclose()
        return res, learned

    res, learned = run(go())
    assert [a.curie for a in res.annotations] == ["MONDO:0010679", "NCBIGene:1756"]  # kept, not dropped
    assert all(a.id_check == "unverified" for a in res.annotations)
    assert res.status == "needs_review"
    assert sum("could not be verified" in r for r in res.review_reasons) == 2
    assert "could not check" in learned["error"]


def test_a_mygene_outage_raises_and_only_404_means_no_such_gene(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        url = "https://mygene.info/v3/gene/1756"

        async def unavailable(u, params=None):
            return httpx.Response(503, request=httpx.Request("GET", url))

        engine.genes._send = unavailable
        with pytest.raises(httpx.HTTPStatusError):
            await engine.genes.get("NCBIGene:1756")

        async def missing(u, params=None):
            return httpx.Response(404, request=httpx.Request("GET", url))

        engine.genes._send = missing
        assert await engine.genes.get("NCBIGene:999999999") is None
        await engine.aclose()

    run(go())


def test_a_curated_table_that_fails_is_not_downloaded_again_at_once(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        table = engine.sources.adapter("maxo_annotations")
        calls = 0

        async def broken(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise SourceError("maxo_annotations: ConnectError")

        table._request = broken
        for _ in range(3):
            with pytest.raises(SourceError):
                await table.rows_for("MONDO:0010679")
        await engine.aclose()
        return calls

    assert run(go()) == 1


# ------------------------------------------------------------------ curated profiles, all of them
def test_every_page_of_a_curated_profile_is_read(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        profile = await engine.sources.adapter("monarch").phenotypes_of("MONDO:0010679", page=1)
        await engine.aclose()
        return profile

    assert [p["id"] for p in run(go())] == ["HP:0003701", "HP:0003202", "HP:0001270"]


# ------------------------------------------------------------------ proposals stay in their folder
def test_a_proposal_cannot_be_written_outside_its_folder(knowledge_dir):
    p = checks.Proposal(kind="other", title="x", problem="p", created="../../../escaped")
    checks.propose_change(knowledge_dir, p, "someone/fork")
    written = [f for f in knowledge_dir.parent.rglob("*.yaml") if "x" in f.stem and "proposals" in f.parts]
    assert written and all(f.parent == knowledge_dir / "proposals" for f in written)
    assert not list(knowledge_dir.parent.parent.glob("escaped*"))


# ------------------------------------------------------------------ scoring: one answer counts once
def test_one_predicted_id_cannot_satisfy_two_expected_terms():
    ex = Example(
        id="two",
        title="two terms",
        text="weakness and proximal weakness",
        annotations=[
            ExpectedAnnotation(mention="weakness", curie="HP:0001324", acceptable=["HP:0003701"]),
            ExpectedAnnotation(mention="proximal weakness", curie="HP:0003701"),
        ],
    )
    row = score_example(ex, [ann("HP:0003701")])
    assert row["tp"] == 1 and row["fn"] == 1 and row["precision"] == 1.0 and row["jaccard"] == 0.5


# ------------------------------------------------------------------ HTTP guards
def test_rest_routes_refuse_other_hosts_and_web_origins(knowledge_dir, fake_services):
    with TestClient(create_app(Settings())) as client:
        assert client.get("/status").status_code == 200
        assert client.get("/status", headers={"Host": "evil.example"}).status_code == 421
        assert client.get("/refine/examples", headers={"Origin": "http://evil.example"}).status_code == 403
        assert client.get("/status", headers={"Origin": "http://localhost:3000"}).status_code == 200


def test_the_token_guards_mcp_only_and_any_bearer_case_works(knowledge_dir, fake_services):
    s = Settings()
    s.admin_token = "secret"
    with TestClient(create_app(s)) as client:
        assert client.get("/nope").status_code == 404  # not a misleading 401
        h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        assert client.post("/mcp", json=body, headers=h).status_code == 401
        ok = client.get("/refine/guidelines", headers={"Authorization": "bearer secret"})
        assert ok.status_code == 200


def test_whitespace_text_is_a_clear_422(knowledge_dir, fake_services):
    with TestClient(create_app(Settings())) as client:
        assert client.post("/refer", json={"text": "   "}).status_code == 422


def test_running_tests_is_not_marked_read_only():
    a = TOOL_ANNOTATIONS["run_tests"]
    assert a.read_only_hint is False and a.open_world_hint is True


def test_cli_errors_are_messages_not_tracebacks(knowledge_dir):
    with pytest.raises(SystemExit) as stop:
        cli.main(["consistency"])
    assert str(stop.value.code).startswith("error: give a run_id")


def test_an_acceptable_id_does_not_steal_another_terms_exact_id():
    ex = Example(
        id="pair",
        title="pair",
        text="proximal weakness and weakness",
        annotations=[
            ExpectedAnnotation(mention="proximal weakness", curie="HP:0003701", acceptable=["HP:0001324"]),
            ExpectedAnnotation(mention="weakness", curie="HP:0001324"),
        ],
    )
    row = score_example(ex, [ann("HP:0003701"), ann("HP:0001324")])
    assert row["tp"] == 2 and row["fp"] == 0 and row["fn"] == 0


def test_host_names_match_in_any_case_and_ports_must_be_numbers():
    from description_to_ontology_plus_mcp.security import host_allowed

    allowed = ["localhost", "localhost:*"]
    assert host_allowed("LOCALHOST:8000", allowed)
    assert host_allowed("localhost", allowed)
    assert not host_allowed("localhost:80@evil.com", allowed)
    assert not host_allowed("http://localhost:3000.evil.com", [f"http://{h}" for h in allowed])


def test_any_host_also_means_any_origin(knowledge_dir, fake_services, monkeypatch):
    monkeypatch.setenv("DESCRIPTION_TO_ONTOLOGY_ALLOWED_HOSTS", "*")
    with TestClient(create_app(Settings())) as client:
        assert client.get("/status", headers={"Origin": "http://testserver"}).status_code == 200


def test_a_lookup_during_an_outage_is_a_503(knowledge_dir, fake_services, monkeypatch):
    async def down(self, curie):
        raise httpx.ConnectError("service down")

    monkeypatch.setattr(Engine, "resolve", down)
    with TestClient(create_app(Settings())) as client:
        r = client.get("/terms/MONDO:0010679")
        assert r.status_code == 503 and "try again later" in r.json()["detail"]
