from __future__ import annotations

import asyncio

import pytest

from description_to_ontology_plus_mcp.brain import AnthropicBrain
from description_to_ontology_plus_mcp.config import Settings
from description_to_ontology_plus_mcp.knowledge import KnowledgeStore
from description_to_ontology_plus_mcp.models import Correction, Mention
from description_to_ontology_plus_mcp.pipeline import BrainUnavailable, Engine
from description_to_ontology_plus_mcp.textsim import TfidfIndex, jaccard, normalize

from .conftest import FakeAnthropic


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ text similarity
def test_normalize_and_jaccard():
    assert normalize("Type-2  Diabetes!") == normalize("type 2 diabetes") == "type 2 diabete"
    assert normalize("Keratinocytes") == normalize("keratinocyte")
    assert normalize("mice") == "mice" and normalize("stress") == "stress"
    assert jaccard("muscle weakness", "Muscle weakness") == 1.0
    assert jaccard("muscle weakness", "kidney") == 0.0


def test_tfidf_prefers_related_doc():
    idx = TfidfIndex({"a": "dystrophin muscle sarcolemma", "b": "leptin obesity hypothalamus"})
    assert idx.query("obese mice lacking leptin", k=1)[0][0] == "b"


# ------------------------------------------------------------------ knowledge store
def test_similar_examples_finds_the_relevant_one(knowledge_dir):
    store = KnowledgeStore(knowledge_dir)
    hits = store.similar_examples("mice without leptin overeat and become obese", k=1)
    assert hits[0].id == "lep-ob-mouse"
    hits = store.similar_examples("mice without leptin overeat", k=2, exclude={"lep-ob-mouse"})
    assert len(hits) == 2 and "lep-ob-mouse" not in {h.id for h in hits}  # padded, never leaked


def test_guidelines_add_remove(knowledge_dir):
    store = KnowledgeStore(knowledge_dir)
    n = len(store.list_guidelines())
    g = store.add_guideline("Prefer UBERON over FMA.", ["anatomy"])
    assert len(store.list_guidelines()) == n + 1
    assert store.remove_guideline(g.id)
    assert len(store.list_guidelines()) == n


def test_dictionary_precedence(knowledge_dir):
    store = KnowledgeStore(knowledge_dir)
    e, _ = store.upsert_entry("DMD", "MONDO:0010679", "learned", "usage", "disease")
    e, _ = store.upsert_entry("dmd", "MONDO:0010679", "learned", "usage", "disease")
    assert e.status == "learned" and e.count == 2  # reinforced by repeated use
    e, _ = store.upsert_entry("DMD", "MONDO:0010679", "rejected", "curator", "disease")
    assert e.status == "rejected" and e.count == 1 and e.source == "curator"  # a person overrides
    e, changed = store.upsert_entry("DMD", "MONDO:0010679", "learned", "usage", "disease")
    assert e.status == "rejected" and not changed  # learning never overrides a person's rejection
    assert len(store.list_dictionary()) == 1
    assert store.entries_in_text("Boys with DMD lose ambulation")


# ------------------------------------------------------------------ grounding + learned priors
def test_grounding_ranks_and_applies_priors(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        m = Mention(text="Duchenne muscular dystrophy", kind="disease", query="Duchenne muscular dystrophy")
        [g] = await engine.ground([m])
        assert g.candidates[0].curie == "MONDO:0010679"

        # A curator rejects the top hit and confirms the animal-model term for this phrase.
        engine.store.upsert_entry("Duchenne muscular dystrophy", "MONDO:0010679", "rejected", "curator", "disease")
        engine.store.upsert_entry("Duchenne muscular dystrophy", "MONDO:1010199", "confirmed", "curator", "disease")
        [g] = await engine.ground([m])
        top = g.candidates[0]
        assert top.curie == "MONDO:1010199" and top.prior == "confirmed"
        assert next(c for c in g.candidates if c.curie == "MONDO:0010679").prior == "rejected"
        await engine.aclose()

    run(go())


def test_learned_entry_search_missed_is_scored_fairly(knowledge_dir, fake_services):
    """A learned ID that search never returned still gets credit for fitting the wording.

    Learned beats a loose search hit, an exact label match beats a merely learned guess,
    and a person's confirmation beats both.
    """

    async def go():
        engine = Engine(Settings())
        m = Mention(text="muscle weakness", kind="phenotype", query="muscle weakness")
        # The fake search for 'muscle weakness' only returns HP:0001324 (exact label match).
        engine.store.upsert_entry("muscle weakness", "MP:0001261", "learned", "usage", "phenotype")
        [g] = await engine.ground([m])
        top = g.candidates[0]
        assert top.curie == "HP:0001324" and top.prior is None
        learned = next(c for c in g.candidates if c.curie == "MP:0001261")
        assert learned.prior == "learned" and learned.label == "obese"  # pulled in, label from OLS

        engine.store.upsert_entry("muscle weakness", "MP:0001261", "confirmed", "curator", "phenotype")
        [g] = await engine.ground([m])
        assert g.candidates[0].curie == "MP:0001261" and g.candidates[0].prior == "confirmed"
        await engine.aclose()

    run(go())


def test_gene_grounding(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        [g] = await engine.ground([Mention(text="DMD", kind="gene", query="DMD")])
        assert g.candidates[0].curie == "NCBIGene:1756"
        assert "HGNC:2928" in g.candidates[0].xrefs
        await engine.aclose()

    run(go())


def test_crosswalk_both_directions(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        assert await engine.ols.crosswalk("MONDO:0010679", "DOID") == ["DOID:11723"]
        assert await engine.ols.crosswalk("DOID:11723", "MONDO") == ["MONDO:0010679"]
        await engine.aclose()

    run(go())


# ------------------------------------------------------------------ full pipeline with a fake Claude
READING = {
    "summary": "Dystrophin loss causes DMD.",
    "function": "Anchors the cytoskeleton.",
    "mechanism": "Bridges actin and the DGC.",
    "why": "Protects the sarcolemma.",
    "mentions": [
        {
            "text": "Duchenne muscular dystrophy",
            "kind": "disease",
            "query": "Duchenne muscular dystrophy",
            "alt_queries": [],
            "evidence": "boys with Duchenne",
            "implied": False,
        },
        {
            "text": "sarcolemma",
            "kind": "cellular_component",
            "query": "sarcolemma",
            "alt_queries": [],
            "evidence": "at the sarcolemma",
            "implied": False,
        },
        {
            "text": "muscle weakness",
            "kind": "phenotype",
            "query": "muscle weakness",
            "alt_queries": [],
            "evidence": "progressive muscle weakness",
            "implied": False,
        },
    ],
    "relations": [{"subject": "DMD loss", "predicate": "causes", "object": "muscle weakness", "evidence": ""}],
}
CHOICE = {
    "decisions": [
        {"mention_index": 0, "curie": "MONDO:0010679", "match_type": "exact", "confidence": 0.97, "rationale": "exact"},
        # An invented ID that was never a candidate: the pipeline must drop it.
        {"mention_index": 1, "curie": "GO:9999999", "match_type": "exact", "confidence": 0.9, "rationale": "made up"},
        {"mention_index": 2, "curie": "HP:0001324", "match_type": "exact", "confidence": 0.5, "rationale": "ok"},
    ],
    "notes": "",
}


def make_engine(fake: FakeAnthropic) -> Engine:
    settings = Settings()
    settings.brain = "anthropic"
    engine = Engine(settings)
    engine.brain = AnthropicBrain("claude-opus-5-5", "high", "default", client=fake.client())
    return engine


def test_analyze_end_to_end(knowledge_dir, fake_services):
    fake = FakeAnthropic([READING, CHOICE])

    async def go():
        engine = make_engine(fake)
        res = await engine.analyze("Loss of dystrophin at the sarcolemma causes Duchenne muscular dystrophy.")
        await engine.aclose()
        return engine, res

    engine, res = run(go())
    by = {a.mention: a for a in res.annotations}
    assert by["Duchenne muscular dystrophy"].curie == "MONDO:0010679"
    assert by["Duchenne muscular dystrophy"].xrefs == ["DOID:11723"]  # crosswalk added
    assert by["sarcolemma"].curie is None  # invented ID dropped
    assert res.status == "needs_review"  # dropped ID + low confidence
    assert any("not a candidate" in r for r in res.review_reasons)
    assert engine.store.get_run(res.run_id) is not None

    # The request the SDK actually sent: model, structured output, adaptive thinking, fallbacks.
    body = fake.requests[0]
    assert body["model"] == "claude-opus-5-5"
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"]["effort"] == "high"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["fallbacks"] == "default"
    # The similar worked example was shown to the brain.
    content = body["messages"][0]["content"]
    assert "duchenne-dystrophin" in content[0]["text"]  # examples in the stable, cached block
    assert content[0]["cache_control"] == {"type": "ephemeral"} and "<text>" in content[1]["text"]


def test_feedback_confirm_promote_loop(knowledge_dir, fake_services):
    fake = FakeAnthropic([READING, CHOICE])

    async def go():
        engine = make_engine(fake)
        res = await engine.analyze("Loss of dystrophin at the sarcolemma causes Duchenne muscular dystrophy.")
        out = await engine.feedback(
            res.run_id,
            [Correction(mention="sarcolemma", correct_curie="GO:0042383", note="plasma membrane of muscle")],
        )
        await engine.aclose()
        return engine, res, out

    engine, res, out = run(go())
    assert out["run_status"] == "reviewed" and not out["problems"]
    fixed = engine.store.get_run(res.run_id)
    assert next(a for a in fixed.annotations if a.mention == "sarcolemma").curie == "GO:0042383"
    assert any(e.curie == "GO:0042383" and e.status == "confirmed" for e in engine.store.list_dictionary())

    confirmed = engine.confirm_run(res.run_id)
    assert confirmed["confirmed"] == 3
    ex = engine.promote_run(res.run_id, "DMD sarcolemma test")
    assert engine.store.get_example(ex.id).annotations


def test_feedback_rejects_unknown_ids(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        out = await engine.feedback(None, [Correction(mention="x", correct_curie="GO:0000000")])
        await engine.aclose()
        return out

    out = run(go())
    assert out["problems"] and not out["recorded"]


def test_client_mode_needs_no_key(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        with pytest.raises(BrainUnavailable):
            await engine.analyze("anything")
        res = await engine.record_client_analysis(
            "Mice became obese.",
            "s",
            "f",
            "m",
            "w",
            [],
            [
                {
                    "mention": "obese",
                    "kind": "phenotype",
                    "curie": "MP:0001261",
                    "confidence": 0.95,
                    "match_type": "exact",
                }
            ],
        )
        await engine.aclose()
        return res

    res = run(go())
    assert res.annotations[0].label == "obese" and res.status == "auto"


# ------------------------------------------------------------------ the plus: learning from use
def _client_obese(engine, phrase="severely obese mice", conf=0.95):
    return engine.record_client_analysis(
        f"The {phrase} ate constantly.",
        "s",
        "f",
        "m",
        "w",
        [],
        [{"mention": phrase, "kind": "phenotype", "curie": "MP:0001261", "confidence": conf, "match_type": "exact"}],
    )


def test_usage_grows_the_dictionary(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        first = await _client_obese(engine)
        second = await _client_obese(engine)
        [entry] = engine.store.list_dictionary("learned")
        assert first.learned and second.learned
        assert entry.phrase == "severely obese mice" and entry.curie == "MP:0001261" and entry.count == 2
        assert entry.source == "ai"

        # Next time the phrase is grounded, the learned mapping is pulled in and ranked first,
        # even though ontology search alone finds nothing for this phrasing.
        m = Mention(text="severely obese mice", kind="phenotype", query="severely obese mice")
        [g] = await engine.ground([m])
        assert g.candidates[0].curie == "MP:0001261" and g.candidates[0].prior == "learned"

        # Low confidence is never learned; neither is a phrase that is just the term's label.
        low = await _client_obese(engine, "fat mice", conf=0.5)
        same = await _client_obese(engine, "obese")
        assert not low.learned and not same.learned

        # A person rejects it: it stops being suggested and further use cannot bring it back.
        assert engine.review_entry("severely obese mice", "MP:0001261", "rejected")["entry"]["status"] == "rejected"
        again = await _client_obese(engine)
        assert not again.learned
        [g] = await engine.ground([m])
        assert all(c.prior != "learned" for c in g.candidates)
        await engine.aclose()

    run(go())


def test_learning_can_be_switched_off(knowledge_dir, fake_services):
    cfg = knowledge_dir / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("auto_learn: true", "auto_learn: false"), encoding="utf-8")

    async def go():
        engine = Engine(Settings())
        res = await _client_obese(engine)
        await engine.aclose()
        return engine, res

    engine, res = run(go())
    assert not res.learned and not engine.store.list_dictionary()


def test_learn_term_checks_the_id(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        bad = await engine.learn_term("ob/ob", "MP:9999999", "phenotype")
        good = await engine.learn_term(
            "ob/ob", "MP:0001261", "phenotype", "strain name for leptin-deficient obese mice"
        )
        await engine.aclose()
        return bad, good

    bad, good = run(go())
    assert "error" in bad
    assert good["entry"]["label"] == "obese" and good["entry"]["status"] == "learned"


def test_client_mode_genes_get_labels_and_fake_genes_are_dropped(knowledge_dir, fake_services):
    async def go():
        engine = Engine(Settings())
        res = await engine.record_client_analysis(
            "Dystrophin (DMD) loss.",
            "s",
            "f",
            "m",
            "w",
            [],
            [
                {"mention": "dystrophin", "kind": "gene", "curie": "NCBIGene:1756", "confidence": 0.95},
                {"mention": "made-up gene", "kind": "gene", "curie": "NCBIGene:999999999", "confidence": 0.95},
            ],
        )
        await engine.aclose()
        return res

    res = run(go())
    assert res.annotations[0].label.startswith("DMD (human)") and "HGNC:2928" in res.annotations[0].xrefs
    assert res.annotations[1].curie is None and res.status == "needs_review"
