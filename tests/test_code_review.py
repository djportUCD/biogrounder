"""What a read through the whole code found: places where a failure, or two things at once, gave a wrong or
lost answer, and what must still hold where the code was made faster."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from httpx import Response

from biogrounder import benchmarks, checks, knowledge
from biogrounder.api import create_app
from biogrounder.config import Settings
from biogrounder.export import run_to_kgx
from biogrounder.genes import GeneClient
from biogrounder.knowledge import KnowledgeStore
from biogrounder.models import Correction, Mention, Relation
from biogrounder.ols import OLSClient
from biogrounder.pipeline import Engine, _confidence
from biogrounder.textsim import jaccard, normalize

from .conftest import mydisease
from .test_core import run
from .test_run_record import chat

pytestmark = pytest.mark.usefixtures("knowledge_dir")  # make_engine would write into the repository's otherwise

TEXT = "Duchenne muscular dystrophy, caused by mutations in DMD, gives muscle weakness."
DISEASE = {
    "mention": "Duchenne muscular dystrophy",
    "kind": "disease",
    "curie": "MONDO:0010679",
    "match_type": "exact",
    "confidence": 0.95,
}
WEAK = {
    "mention": "muscle weakness",
    "kind": "phenotype",
    "curie": "HP:0001324",
    "match_type": "exact",
    "confidence": 0.95,
}
GENE = {"mention": "DMD", "kind": "gene", "curie": "NCBIGene:1756", "match_type": "exact", "confidence": 0.95}
MYDISEASE = r"https://mydisease\.info/v1/query.*"
DOWN = Response(503)


def does(work):
    async def go():
        engine = Engine(Settings())
        try:
            return await work(engine)
        finally:
            await engine.aclose()

    return run(go())


@pytest.fixture
def no_waiting(monkeypatch):
    """Retries without their pauses."""
    real = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s, *a: real(0, *a))


def corrected(*corrections, picks=(DISEASE, WEAK)):
    async def work(e):
        res = await e.record_client_analysis(TEXT, "", "", "", "", [], list(picks))
        answer = await e.feedback(res.run_id, list(corrections))
        return res, answer, e.store.get_run(res.run_id)

    return does(work)


# ------------------------------------------------------------------ a person's correction
def test_a_corrected_id_gets_its_own_codes_and_links(fake_services):
    before, _, after = corrected(Correction(mention=DISEASE["mention"], correct_curie="HP:0003701", kind="phenotype"))
    assert before.annotations[0].codes["OMIM"] == ["310200"]
    a = next(a for a in after.annotations if a.mention == DISEASE["mention"])
    assert (a.curie, a.ontology, a.id_check) == ("HP:0003701", "hp", "valid")
    assert "OMIM" not in a.codes and a.xrefs == [] and "MONDO:0010679" not in str(a.codes)
    assert not any(r.get("source") == "monarch" for r in a.related)


def test_a_rejected_id_leaves_nothing_behind(fake_services):
    _, _, after = corrected(Correction(mention=DISEASE["mention"], wrong_curie="MONDO:0010679"))
    a = next(a for a in after.annotations if a.mention == DISEASE["mention"])
    assert a.curie is None and a.codes == {} and a.xrefs == [] and a.related == []
    assert (a.ontology, a.id_check, a.text_support, a.sources) == (None, None, None, [])


def test_a_correction_that_failed_keeps_the_run_in_the_queue(fake_services):
    unsure = WEAK | {"confidence": 0.3}
    _, answer, after = corrected(
        Correction(mention="muscle weakness", correct_curie="HP:9999999"), picks=(DISEASE, unsure)
    )
    assert answer["problems"] and after.status == answer["run_status"] == "needs_review"
    assert any("low confidence" in r for r in after.review_reasons)


# ------------------------------------------------------------------ two things at once
def test_looking_up_connections_keeps_a_review_made_meanwhile(fake_services):
    async def work(e):
        res = await e.record_client_analysis(TEXT, "", "", "", "", [], [DISEASE, WEAK | {"confidence": 0.3}])
        assert res.status == "needs_review"

        async def slow(terms, with_papers=True):
            e.confirm_run(res.run_id)
            return {"connections": [], "variant_links": []}

        e.literature_connections = slow
        await e.connect_run(res.run_id)
        return e.store.get_run(res.run_id)

    assert does(work).status == "reviewed"


def test_two_writers_of_one_file_do_not_share_a_half_written_copy(tmp_path, monkeypatch):
    names = []
    real = knowledge.Path.replace

    def replace(self, target):
        names.append(self.name)
        return real(self, target)

    monkeypatch.setattr(knowledge.Path, "replace", replace)
    for _ in range(2):
        knowledge._atomic_write(tmp_path / "own" / "dictionary.yaml", "entries: []\n")
    assert len(set(names)) == 2 and [p.name for p in (tmp_path / "own").iterdir()] == ["dictionary.yaml"]


def test_two_servers_on_one_folder_keep_each_others_entries(knowledge_dir):
    stores = [KnowledgeStore(knowledge_dir) for _ in range(2)]
    start = threading.Barrier(2)
    errors = []

    def learn(n):
        start.wait()
        try:
            for i in range(15):
                stores[n].upsert_entry(f"server {n} phrase {i}", f"HP:000{n}{i:03d}", "learned")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=learn, args=(n,)) for n in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    have = {e.phrase for e in KnowledgeStore(knowledge_dir).list_dictionary()}
    assert not errors and {f"server {n} phrase {i}" for n in range(2) for i in range(15)} <= have


def test_a_lock_held_by_a_process_that_dies_or_a_read_only_folder_does_not_stop_a_change(knowledge_dir, monkeypatch):
    store = KnowledgeStore(knowledge_dir)
    hold = (
        "import sys, os, pathlib; from biogrounder.knowledge import _FolderLock;"
        "_FolderLock(pathlib.Path(sys.argv[1])).__enter__(); print('held', flush=True); sys.stdin.read(); os._exit(1)"
    )
    other = subprocess.Popen(
        [sys.executable, "-c", hold, str(knowledge_dir)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        assert other.stdout.readline().strip() == b"held"
        threading.Timer(0.5, other.kill).start()
        start = time.monotonic()
        assert store.upsert_entry("weak muscles", "HP:0001324", "learned")
        assert 0.3 < time.monotonic() - start < 5  # waited for the other, and not longer than it lived
    finally:
        other.kill()
        other.communicate()

    def refused(*a, **kw):
        raise PermissionError(13, "read-only")

    monkeypatch.setattr(knowledge.os, "open", refused)
    start = time.monotonic()
    assert store.upsert_entry("very weak muscles", "HP:0001324", "learned")
    assert time.monotonic() - start < 2


# ------------------------------------------------------------------ one lookup that fails
ROWS = "1\t0\t27\tDuchenne muscular dystrophy\tDisease\tMESH:D020388\n1\t50\t53\tDMD\tGene\t1756"


def test_a_scan_keeps_its_terms_when_the_bridge_to_mondo_is_down(fake_services, no_waiting):
    fake_services.get(url__regex=MYDISEASE).mock(return_value=DOWN)
    hints = does(lambda e: e.sources.adapter("pubtator_text")._parse(ROWS))
    assert [h.curie for h in hints] == ["MESH:D020388", "NCBIGene:1756"]


def test_a_failed_search_is_a_lookup_error_of_a_benchmark_and_not_only_a_wrong_answer(fake_services, no_waiting):
    fake_services.get(url__regex=r"https://www\.ebi\.ac\.uk/ols4/api/search.*").mock(return_value=DOWN)
    docs = [benchmarks.Document("1", TEXT, [benchmarks.GoldMention("sarcolemma", "anatomy", ["GO:0042383"])])]
    out = does(lambda e: benchmarks.normalize(e, docs))
    assert out["lookup_errors"] == 1


def test_a_proposal_that_cannot_be_read_does_not_hide_the_others(knowledge_dir):
    folder = knowledge_dir / "proposals"
    folder.mkdir(exist_ok=True)
    (folder / "a.yaml").write_text("title: [unclosed", encoding="utf-8")
    (folder / "b.yaml").write_text("- a list", encoding="utf-8")
    (folder / "c.yaml").write_text("title: fine\nkind: other\n", encoding="utf-8")
    listed = {p["file"]: p for p in checks.list_proposals(knowledge_dir)}
    assert listed["c.yaml"]["title"] == "fine" and "error" in listed["a.yaml"] and "error" in listed["b.yaml"]


# ------------------------------------------------------------------ the REST API
@pytest.fixture
def api(fake_services):
    with TestClient(create_app(Settings()), raise_server_exceptions=False) as client:
        yield client


def test_editing_an_example_over_rest_keeps_what_it_forbids(api, knowledge_dir):
    body = {
        "title": "Weakness",
        "text": "No seizures.",
        "annotations": [],
        "forbidden": [{"mention": "seizures", "reason": "negated"}],
    }
    made = api.post("/refine/examples", json=body).json()
    assert made["forbidden"][0]["mention"] == "seizures"
    # A client that does not know the field sends it back without it: what was there is not thrown away.
    del body["forbidden"]
    kept = api.put(f"/refine/examples/{made['id']}", json=body | {"notes": "n"}).json()
    assert kept["notes"] == "n" and kept["forbidden"][0]["mention"] == "seizures"


def test_rest_says_when_a_source_is_down_instead_of_an_internal_error(api, fake_services, no_waiting):
    fake_services.get(url__regex=r"https://www\.ebi\.ac\.uk/ols4/api/(ontologies/[a-z]+/)?terms.*").mock(
        return_value=DOWN
    )
    assert api.get("/crosswalk/MONDO:0010679").status_code == 503


# ------------------------------------------------------------------ exports
def test_two_relations_between_the_same_terms_are_both_exported(fake_services):
    said = [Relation(subject="DMD", predicate=p, object="muscle weakness") for p in ("causes", "worsens")]
    res = does(lambda e: e.record_client_analysis(TEXT, "", "", "", "", said, [GENE, WEAK]))
    edges = run_to_kgx(res)["edges"]
    assert {"causes", "worsens"} <= {e.get("original_predicate") for e in edges}
    assert len({e["id"] for e in edges}) == len(edges)


# ------------------------------------------------------------------ numbers and shapes from outside
@pytest.mark.parametrize(("given", "kept"), [(95, 0.95), (-1, 0.0), (0.4, 0.4), (float("nan"), 0.0)])
def test_a_confidence_is_between_0_and_1(fake_services, given, kept):
    res = does(lambda e: e.record_client_analysis(TEXT, "", "", "", "", [], [DISEASE | {"confidence": given}]))
    assert res.annotations[0].confidence == kept


def test_a_definition_given_as_one_text_is_read_whole(fake_services):
    term = {"obo_id": "HP:0000001", "label": "All", "ontology_name": "hp", "description": "Root of all terms."}
    fake_services.get(url__regex=r"https://www\.ebi\.ac\.uk/ols4/api/(ontologies/[a-z]+/)?terms.*").mock(
        return_value=Response(200, json={"_embedded": {"terms": [term]}})
    )
    assert run(OLSClient().get_term("HP:0000001")).definition == "Root of all terms."


# ------------------------------------------------------------------ genes
def test_the_same_gene_asked_many_times_at_once_is_one_request(fake_services):
    dmd = {"entrezgene": "1756", "symbol": "DMD", "name": "dystrophin", "taxid": 9606}
    route = fake_services.get(url__regex=r"https://mygene\.info/v3/gene/.*")
    route.mock(return_value=Response(200, json=dmd))

    async def go():
        genes = GeneClient()
        got = await asyncio.gather(*(genes.get("NCBIGene:1756") for _ in range(10)))
        got[0].label = "changed by one caller"
        again = await genes.get("NCBIGene:1756")
        await genes.aclose()
        return got, again

    got, again = run(go())
    assert route.call_count == 1 and all(g.curie == "NCBIGene:1756" for g in got)
    assert again.label.startswith("DMD (human)")


def test_mygene_is_asked_again_when_it_says_too_many_requests(fake_services, no_waiting):
    route = fake_services.get(url__regex=r"https://mygene\.info/v3/gene/.*")
    route.mock(side_effect=[Response(429), Response(200, json={"entrezgene": "1756", "symbol": "DMD", "taxid": 9606})])
    assert run(GeneClient().get("NCBIGene:1756")).curie == "NCBIGene:1756"


# ------------------------------------------------------------------ the dictionary, made faster
def test_the_dictionary_finds_the_same_entries_as_comparing_every_one(knowledge_dir):
    store = KnowledgeStore(knowledge_dir)
    phrases = [
        "chronic kidney disease",
        "kidney disease, chronic",
        "chronic disease of the kidney",
        "chronic kidney disease stage 5",
        "Th17 response",
        "TGF-β signalling",
        "TGF-beta signaling",
        "the of",  # only words that do not count
        "of the",
        "ob/ob",
    ]
    store.upsert_entries([{"phrase": p, "curie": f"X:{n}", "status": "learned"} for n, p in enumerate(phrases)])
    for asked in [*phrases, "kidney", "chronic kidney diseases", "", "nothing like it"]:
        key = normalize(asked)
        slow = [
            e
            for e in store.list_dictionary()
            if normalize(e.phrase) == key or jaccard(normalize(e.phrase), key) >= 0.75
        ]
        assert store.entries_for_phrase(asked) == slow, asked


# ------------------------------------------------------------------ a model server that is busy
def busy_then(monkeypatch, *answers):
    """Ask a model server that gives these answers in turn: its last answer's status, and the waits between."""
    waits, left = [], list(answers)

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr("biogrounder.brain.asyncio.sleep", sleep)

    async def go():
        brain = chat([])
        await brain.client.aclose()
        brain.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: left.pop(0)))
        try:
            return (await brain._ask("POST", "/chat/completions", json={})).status_code
        finally:
            await brain.client.aclose()

    return run(go()), waits, len(left)


def test_a_busy_model_server_is_asked_again(monkeypatch):
    assert busy_then(monkeypatch, Response(429), Response(503), Response(200)) == (200, [2.0, 6.0], 0)
    assert busy_then(monkeypatch, Response(429, headers={"retry-after": "5"}), Response(200)) == (200, [5.0], 0)
    assert busy_then(monkeypatch, *[Response(429)] * 4) == (429, [2.0, 6.0], 1)  # three times in all


def test_a_model_server_that_names_a_long_wait_or_breaks_is_not_asked_again(monkeypatch):
    assert busy_then(monkeypatch, Response(429, headers={"retry-after": "3600"}), Response(200)) == (429, [], 1)
    assert busy_then(monkeypatch, Response(500), Response(200)) == (500, [], 1)


# ------------------------------------------------------------------ found by the review of these fixes
AUTOCOMPLETE = r"https://www\.ncbi\.nlm\.nih\.gov/research/pubtator3-api/entity/autocomplete/.*"


def down_for(ident):
    """MyDisease, down for this one MeSH ID only."""
    return lambda q: DOWN if ident in q.url.params["q"] else mydisease(q)


def test_a_bridge_that_is_down_is_said_and_the_rest_is_kept(fake_services, no_waiting):
    two = [{"db": "ncbi_mesh", "db_id": i, "name": i} for i in ("D020388", "D000001")]
    fake_services.get(url__regex=AUTOCOMPLETE).mock(return_value=Response(200, json=two))
    fake_services.get(url__regex=MYDISEASE).mock(side_effect=down_for("D000001"))

    async def work(e):
        [g] = await e.ground([Mention(text="DMD", kind="disease", query=DISEASE["mention"])])
        return g, await e.sources.ask("pubtator", DISEASE["mention"], "disease")

    g, asked = does(work)
    assert "MONDO:0010679" in [c["curie"] for c in asked["candidates"]] and "D000001" in asked["warning"]
    assert ("pubtator", "helper search") in [f[:2] for f in g._failed] and any("D000001" in n for n in g.helper_notes)


def test_a_scan_that_could_not_be_bridged_can_be_asked_again(fake_services, no_waiting):
    route = fake_services.get(url__regex=MYDISEASE)
    route.mock(return_value=DOWN)

    async def work(e):
        async def rows(*_):
            return ROWS

        e.sources.adapter("pubtator_text")._job = rows
        res = await e.record_client_analysis(TEXT, "", "", "", "", [], [WEAK])
        await e.complete_run(res.run_id, 5)
        down = e.store.get_run(res.run_id)
        route.mock(side_effect=mydisease)
        await e.retry_run(res.run_id, 5)
        return down, e.store.get_run(res.run_id)

    down, up = does(work)
    [failed] = [f for f in down.failed_lookups if f.step == "text scan"]
    assert failed.redo == "retry" and "MeSH" in failed.missing
    assert "MESH:D020388" in [h["curie"] for h in down.outside_annotations]
    curies = [h["curie"] for h in up.outside_annotations]
    assert "MONDO:0010679" in curies and "MESH:D020388" not in curies
    assert not [f for f in up.failed_lookups if f.step == "text scan"]


def test_a_failed_correction_of_a_listed_phrase_leaves_it_listed(fake_services):
    wrong = Correction(mention="weakness", wrong_curie="MP:0001261", correct_curie="HP:9999999")
    before, _, after = corrected(wrong, picks=(WEAK, WEAK | {"mention": "weakness"}))
    assert [(a.curie, a.other_mentions) for a in after.annotations] == [
        (a.curie, a.other_mentions) for a in before.annotations
    ]


def test_two_corrections_at_once_are_both_kept(fake_services):
    async def work(e):
        res = await e.record_client_analysis(TEXT, "", "", "", "", [], [DISEASE, WEAK])
        await asyncio.gather(
            e.feedback(res.run_id, [Correction(mention="muscle weakness", correct_curie="HP:0003701")]),
            e.feedback(res.run_id, [Correction(mention=DISEASE["mention"], wrong_curie="MONDO:0010679")]),
        )
        return e.store.get_run(res.run_id), e.store.list_dictionary("confirmed")

    after, confirmed = does(work)
    assert [a.curie for a in after.annotations] == [None, "HP:0003701"] and after.status == "reviewed"
    assert [e.count for e in confirmed if e.curie == "HP:0003701"] == [1]  # done twice, learned once


def test_confirming_an_id_that_could_not_be_checked_settles_it(fake_services):
    async def work(e):
        real, down = e.sources.resolve, [True]

        async def resolve(curie):
            if down[0] and curie == "HP:0001324":
                raise RuntimeError("down")
            return await real(curie)

        e.sources.resolve = resolve
        res = await e.record_client_analysis(TEXT, "", "", "", "", [], [WEAK])
        assert res.incomplete and res.annotations[0].id_check == "unverified"
        res.annotations[0].sources = ["pubtator"]
        e.store.save_run(res)
        down[0] = False
        await e.feedback(res.run_id, [Correction(mention="muscle weakness", correct_curie="HP:0001324")])
        return e.store.get_run(res.run_id)

    after = does(work)
    assert after.annotations[0].id_check == "valid" and "pubtator" in after.annotations[0].sources
    assert not after.incomplete and not [f for f in after.failed_lookups if f.step == "id check"]


def test_connections_of_an_id_the_run_no_longer_has_are_not_kept(fake_services):
    found = [{"subject_id": s, "object_id": "MONDO:0010679"} for s in ("HP:0001324", "NCBIGene:1756")]

    async def work(e):
        res = await e.record_client_analysis(TEXT, "", "", "", "", [], [DISEASE, WEAK, GENE])

        async def slow(terms, with_papers=True):
            await e.feedback(res.run_id, [Correction(mention="muscle weakness", wrong_curie="HP:0001324")])
            return {"connections": list(found), "variant_links": []}

        e.literature_connections = slow
        await e.connect_run(res.run_id)
        during = e.store.get_run(res.run_id)
        await e.feedback(res.run_id, [Correction(mention="DMD", wrong_curie="NCBIGene:1756")])
        return during, e.store.get_run(res.run_id)

    during, after = does(work)
    assert [c["subject_id"] for c in during.literature_connections] == ["NCBIGene:1756"]
    assert after.literature_connections == []


def test_a_benchmark_counts_a_failed_cross_reference_lookup(fake_services):
    gold = benchmarks.GoldMention(DISEASE["mention"], "disease", ["MESH:D020388"])

    async def work(e):
        async def down(_):
            raise RuntimeError("down")

        e.resolve = down
        e.sources.helpers_for = lambda kind: []
        return await benchmarks.normalize(e, [benchmarks.Document("1", TEXT, [gold])])

    out = does(work)
    assert (out["accuracy_at_1"], out["lookup_errors"]) == (0.0, 1)


def test_a_file_being_replaced_is_read_a_moment_later(knowledge_dir, monkeypatch):
    KnowledgeStore(knowledge_dir).upsert_entry("weak muscles", "HP:0001324", "learned")
    real, refused = knowledge.Path.read_text, []

    def read_text(self, *a, **kw):
        if self.name == "dictionary.yaml" and not refused:
            refused.append(self)
            raise PermissionError(13, "being replaced")
        return real(self, *a, **kw)

    monkeypatch.setattr(knowledge.Path, "read_text", read_text)
    assert KnowledgeStore(knowledge_dir).entries_for_phrase("weak muscles") and refused


def test_a_confidence_too_large_to_be_a_number_is_none():
    assert _confidence(10**400) == 0.0
