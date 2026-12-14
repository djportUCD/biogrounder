"""Variants (rs numbers) in literature connections: how PubTator3's variant entries are matched, connected
and shown, and what is said when it has nothing or does not answer."""

from __future__ import annotations

import pytest
from httpx import Response

from biogrounder.config import Settings
from biogrounder.export import run_to_kgx
from biogrounder.pipeline import Engine

from .test_core import run

RELATIONS = r"https://www\.ncbi\.nlm\.nih\.gov/research/pubtator3-api/relations.*"
MYCHEM = r"https://mychem\.info/v1/query.*"
RS = "dbSNP:rs113993960"
DISEASE = {
    "curie": "MONDO:0010679",
    "label": "Duchenne muscular dystrophy",
    "kind": "disease",
    "codes": {"MeSH": ["D020388"]},
}
METFORMIN = {"curie": "CHEBI:6801", "label": "metformin", "kind": "chemical", "codes": {"MeSH": ["D008687"]}}
PICK = {"mention": "Duchenne muscular dystrophy", "kind": "disease", "curie": "MONDO:0010679", "confidence": 0.95}


def engine_does(work):
    async def go():
        engine = Engine(Settings())
        try:
            return await work(engine)
        finally:
            await engine.aclose()

    return run(go())


def connect(*terms):
    return engine_does(lambda e: e.literature_connections(list(terms)))


def rows(out):
    return {(c["subject_id"], c["relation"], c["object_id"]): c for c in out["connections"]}


def test_a_variant_is_matched_by_its_exact_rs_number(knowledge_dir, fake_services):
    [entity] = connect({"curie": RS})["entities"]
    assert entity["pubtator_id"] == "@VARIANT_p.F508del_CFTR_human" and entity["matched_by"] == "rs number"
    out = connect({"curie": "dbSNP:rs1139"})  # only longer numbers come back: none of them is this one
    assert out["entities"] == [] and out["not_mapped"] == ["dbSNP:rs1139"]
    assert "no entry" in out["variant_links"][0]["note"]


def test_two_names_of_a_relation_are_one_and_the_variant_comes_before_the_disease(knowledge_dir, fake_services):
    out = connect(DISEASE, {"curie": "rs113993960"})  # however the rs number is given
    found = rows(out)
    assert {(k[1], c["publications"]) for k, c in found.items()} == {
        ("associate", 786),
        ("cause", 677),
        ("positive_correlate", 35),
    }
    assert all(k[0] == RS and k[2] == "MONDO:0010679" and not c["directed"] for k, c in found.items())
    assert out["below_min_publications"] == 1


def test_papers_are_asked_for_under_the_name_the_row_has(knowledge_dir, fake_services):
    found = rows(connect(DISEASE, {"curie": RS}))
    asked = found[RS, "positive_correlate", "MONDO:0010679"]["example_papers"][0]["journal"]  # the fake echoes it
    assert asked.startswith("relations:positive_correlation|")


def test_a_drug_acts_on_the_variant_and_the_note_warns_of_the_word(knowledge_dir, fake_services):
    out = connect({"curie": RS}, METFORMIN)
    [c] = out["connections"]
    assert (c["subject_id"], c["relation"], c["object_id"], c["directed"]) == ("CHEBI:6801", "inhibit", RS, True)
    assert "restores a mutant" in out["note"]


def test_links_beyond_the_text_are_listed_apart(knowledge_dir, fake_services):
    out = connect({"curie": RS})  # nothing else in the text to connect it to
    assert out["connections"] == []
    [v] = out["variant_links"]
    assert v["id"] == RS and "note" not in v
    disease, chemical = v["links"]
    assert (disease["kind"], disease["id"]) == ("disease", "MONDO:0010679")
    assert disease["relations"] == [
        {"relation": "associate", "publications": 786},
        {"relation": "cause", "publications": 677},
        {"relation": "positive_correlate", "publications": 35},
    ]
    assert chemical["kind"] == "chemical" and chemical["relations"] == [{"relation": "inhibit", "publications": 159}]


def test_variants_never_push_another_term_out(knowledge_dir, fake_services):
    many = [{"curie": f"dbSNP:rs{n}"} for n in range(5000, 5012)]
    out = connect({"curie": RS}, *many, DISEASE)
    assert "MONDO:0010679" in {c for e in out["entities"] for c in e["curies"]}
    assert len(out["variant_links"]) == 3  # max_variants
    assert out["variant_links"][0]["id"] == RS


def test_an_outage_is_not_shown_as_no_links(knowledge_dir, fake_services):
    fake_services.get(url__regex=RELATIONS).mock(return_value=Response(400))
    [v] = connect({"curie": RS})["variant_links"]
    assert v["links"] == [] and "did not answer for its diseases" in v["note"] and "chemicals" in v["note"]


@pytest.mark.parametrize("myvariant_up", [True, False])
def test_an_rs_number_in_a_runs_text_is_connected_saved_and_exported(knowledge_dir, fake_services, myvariant_up):
    if not myvariant_up:  # its gene is then unknown, but PubTator is asked by the rs number
        fake_services.get(url__regex=r"https://myvariant\.info/v1/query.*").mock(return_value=Response(400))
    text = "Duchenne muscular dystrophy and rs113993960; again rs113993960."

    async def work(e):
        res = await e.record_client_analysis(text, "", "", "", "", [], [PICK])
        answer = await e.connect_run(res.run_id)
        return answer, e.store.get_run(res.run_id)

    answer, saved = engine_does(work)
    assert (RS, "cause", "MONDO:0010679") in rows(answer)
    assert saved.variant_links == answer["variant_links"] and len(saved.variant_links) == 1
    assert ("CFTR" in saved.variant_links[0]["label"]) is myvariant_up
    kgx = run_to_kgx(saved)
    assert {n["id"]: n["category"] for n in kgx["nodes"]}[RS] == ["biolink:SequenceVariant"]
    assert not any("CHEBI" in n["id"] or "MESH" in n["id"] for n in kgx["nodes"])  # not what the text says


def test_one_hop_out_from_a_variant(knowledge_dir, fake_services):
    out = engine_does(lambda e: e.literature_neighbours(RS, "disease", "positive_correlate"))
    assert "error" not in out and "CFTR" in out["label"]
    [n] = out["neighbours"]  # PubTator has it under the older name only
    assert n["relation"] == "positive_correlate" and n["object_id"] == "MONDO:0010679"


def _chem(chebi, name, umls, mesh="M1", **curated):
    return {"chebi": {"id": chebi, "name": name}, "umls": {"mesh": mesh, "name": umls}, **curated}


DRUGCENTRAL = {"drugcentral": {"xrefs": {"mesh_descriptor_ui": "M1"}}}


@pytest.mark.parametrize(
    ("hits", "name", "expected"),
    [
        # MyChem files many compounds under one MeSH code by a loose name match: only the one so named is it.
        (
            [_chem("CHEBI:50916", "lipid kinase inhibitor", "Lipid"), _chem("CHEBI:18059", "lipid", "Lipid")],
            "Lipids",
            "CHEBI:18059",
        ),
        ([_chem("CHEBI:50916", "lipid kinase inhibitor", "Lipid")], "Lipids", None),
        # A curated source with the same code is enough, whatever the names.
        (
            [_chem("CHEBI:66901", "ivacaftor", "VX-770", pharmgkb={"xrefs": {"mesh": "M1"}})],
            "VX 770",
            "CHEBI:66901",
        ),
        # Two records with the code (a drug and its deuterated form): the one of that name.
        (
            [
                _chem("CHEBI:757077", "deutivacaftor", "x", drugcentral={"xrefs": {"mesh_descriptor_ui": "M1"}}),
                _chem("CHEBI:66901", "ivacaftor", "VX-770", drugcentral={"xrefs": {"mesh_descriptor_ui": "M1"}}),
            ],
            "ivacaftor",
            "CHEBI:66901",
        ),
        # DrugCentral gives an ester its parent drug's code: the ester's own name and code are another's.
        (
            [
                _chem("CHEBI:135604", "estradiol enanthate", "estradiol enanthate", "C002027", **DRUGCENTRAL),
                _chem("CHEBI:16469", "17beta-estradiol", "Estradiol", **DRUGCENTRAL),
            ],
            "Estradiol",
            "CHEBI:16469",
        ),
        ([_chem("CHEBI:15903", "beta-D-glucose", "Glucan", "D005936", **DRUGCENTRAL)], "Glucose", None),
    ],
)
def test_a_mesh_code_is_mapped_to_the_compound_it_means_or_to_none(knowledge_dir, fake_services, hits, name, expected):
    fake_services.get(url__regex=MYCHEM).mock(return_value=Response(200, json={"hits": hits}))
    found = engine_does(lambda e: e.sources.adapter("mychem").chebi_for_mesh("M1", name))
    assert (found.curie if found else None) == expected


def test_a_text_without_variants_asks_nothing_more(knowledge_dir, fake_services):
    out = connect(DISEASE, METFORMIN)
    assert out["variant_links"] == []
    assert not any("VARIANT" in str(c) for c in fake_services.relation_calls)
    asked = [str(call.request.url) for call in fake_services.calls]
    assert asked and not any("concept=VARIANT" in u or "myvariant" in u for u in asked)


AUTOCOMPLETE = r"https://www\.ncbi\.nlm\.nih\.gov/research/pubtator3-api/entity/autocomplete/.*"


def test_a_lookup_that_failed_is_not_called_unknown(knowledge_dir, fake_services):
    fake_services.get(url__regex=AUTOCOMPLETE).mock(return_value=Response(400))
    out = connect(DISEASE, *({"curie": f"dbSNP:rs{n}"} for n in range(5000, 5004)))
    assert out["not_mapped"] == []
    assert len(out["warnings"]) == 5 and all("did not answer for" in w for w in out["warnings"])
    assert all("did not answer" in v["note"] for v in out["variant_links"])


@pytest.mark.parametrize("setting", ["max_variants", "links_per_variant"])
def test_either_setting_turns_the_links_off(knowledge_dir, fake_services, setting):
    async def work(e):
        e.store.config["literature"] = {**(e.store.config.get("literature") or {}), setting: 0}
        return await e.literature_connections([{"curie": RS}, DISEASE])

    out = engine_does(work)
    assert out["variant_links"] == [] and out["connections"]


def test_the_links_say_that_they_are_background(knowledge_dir, fake_services):
    for v in connect({"curie": RS}, {"curie": "rs1139"})["variant_links"]:
        assert "not stated by the text" in v["about"]


def test_a_linked_term_that_cannot_be_looked_up_keeps_a_readable_name(knowledge_dir, fake_services, monkeypatch):
    from biogrounder.sources import PubTatorLiterature

    async def down(self, pubtator_id):
        raise RuntimeError("down")

    monkeypatch.setattr(PubTatorLiterature, "resolve", down)
    disease = connect({"curie": RS})["variant_links"][0]["links"][0]
    assert disease["label"] == "Muscular Dystrophy Duchenne" and disease["id"] is None
    assert disease["pubtator_id"] == "@DISEASE_Muscular_Dystrophy_Duchenne"


def test_a_variant_has_one_id_and_name_everywhere(knowledge_dir, fake_services):
    out = engine_does(lambda e: e.literature_neighbours("rs113993960", "disease"))
    assert out["curie"] == RS and all(n["subject_id"] == RS for n in out["neighbours"])
    [entity] = connect({"curie": RS})["entities"]
    assert entity["name"] == "rs113993960"  # PubTator's own name for it is one alias of many
