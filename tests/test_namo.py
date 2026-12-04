"""NAMO (Monarch's New Approach Methodology Ontology): a LinkML schema, not in OLS, searched locally."""

from __future__ import annotations

import asyncio

from biogrounder.config import Settings
from biogrounder.models import Mention
from biogrounder.pipeline import Engine


def run(coro):
    return asyncio.run(coro)


def test_namo_finds_model_systems_and_only_model_systems(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        namo = engine.sources.adapter("namo")
        found = {q: [c.curie for c in await namo.search(q, "assay")] for q in ["organ-on-a-chip", "organoids", "gene"]}
        detail = await engine.resolve("namo:OrganOnChip")
        abstract = await engine.resolve("namo:NAMModel")
        await engine.aclose()
        return found, detail, abstract

    found, detail, abstract = run(go())
    assert found["organ-on-a-chip"][0] == "namo:OrganOnChip"
    assert found["organoids"][0] == "namo:Organoid"
    assert found["gene"] == []  # not a model system
    assert detail.label == "organ-on-chip" and detail.xrefs == ["ISO10991:organ_on_chip"]
    assert detail.iri == "https://w3id.org/monarch-initiative/namo/OrganOnChip"
    assert abstract is None  # abstract grouping classes are not offered as answers


def test_a_namo_answer_is_grounded_and_verified(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        [g] = await engine.ground([Mention(text="liver organoid", kind="assay", query="organoid")])
        res = await engine.record_client_analysis(
            "Liver organoids were exposed to the compound.",
            "",
            "",
            "",
            "",
            [],
            [{"mention": "liver organoids", "kind": "assay", "curie": "namo:Organoid", "confidence": 0.9}],
        )
        await engine.aclose()
        return g, res

    g, res = run(go())
    assert "namo:Organoid" in [c.curie for c in g.candidates]
    [a] = res.annotations
    assert a.curie == "namo:Organoid" and a.id_check == "valid" and a.label == "organoid"


def test_a_changed_file_format_keeps_yesterdays_copy(knowledge_dir, fake_services, monkeypatch):
    """If the daily download no longer parses (or parses to nothing), the last good copy stays in use."""

    async def go():
        engine = Engine(Settings())
        namo = engine.sources.adapter("namo")
        good = await namo._ensure_index()
        namo._loaded -= 86401  # a day later
        monkeypatch.setattr(namo, "_build_index", lambda text: {})
        after = await namo._ensure_index()
        failed = namo._failed
        await engine.aclose()
        return good, after, failed

    good, after, failed = run(go())
    assert good and after is good and failed > 0
