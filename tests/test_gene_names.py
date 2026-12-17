"""Genes by the names papers use: Greek letters, names joined by a slash, names of the protein, and the gene of the
species the text is about. The records below list their names as NCBI and UniProt do."""

from __future__ import annotations

import re

import pytest
from httpx import Response

from biogrounder.config import Settings
from biogrounder.genenames import BY_LETTER, OFFICIAL, OTHER_NAME, how_named, key, parts, spellings, symbol_and_name
from biogrounder.genes import GeneClient
from biogrounder.models import Mention
from biogrounder.pipeline import Engine
from biogrounder.species import species_of

from .test_core import run

MYGENE = r"https://mygene\.info/v3/query.*"
BY_ID = r"https://mygene\.info/v3/gene/.*"
UNIPROT = r"https://rest\.uniprot\.org/uniprotkb/search.*"
NCBI = r"https://api\.ncbi\.nlm\.nih\.gov/datasets/v2/gene/id/.*"


def gene(ident: int, symbol: str, taxon: int, name: str, *alias: str, longer: tuple[str, ...] = ()) -> dict:
    return {
        "entrezgene": str(ident),
        "symbol": symbol,
        "taxid": taxon,
        "name": name,
        "alias": list(alias),
        "other_names": list(longer),
    }


GENES = [
    gene(16176, "Il1b", 10090, "interleukin 1 beta", "IL-1beta", "Il-1b"),
    gene(3553, "IL1B", 9606, "interleukin 1 beta", "IL-1", "IL1-BETA", "IL1F2"),
    gene(5321, "PLA2G4A", 9606, "phospholipase A2 group IVA", "cPLA2-alpha", "PLA2G4"),
    gene(20295, "Ccl17", 10090, "C-C motif chemokine ligand 17", "Tarc", "Abcd-2"),
    gene(6361, "CCL17", 9606, "C-C motif chemokine ligand 17", "TARC", "ABCD-2"),
    gene(26073, "POLDIP2", 9606, "DNA polymerase delta interacting protein 2", "PDIP38", "p38"),
    gene(1432, "MAPK14", 9606, "mitogen-activated protein kinase 14", "RK", "EXIP", "p38", "p38ALPHA"),
    gene(836, "CASP3", 9606, "caspase 3", "CPP32"),
    gene(12367, "Casp3", 10090, "caspase 3", "Caspase-3"),
    gene(3458, "IFNG", 9606, "interferon gamma", "IFG", "IFI"),
    gene(5594, "MAPK1", 9606, "mitogen-activated protein kinase 1", "ERK2"),
    gene(5595, "MAPK3", 9606, "mitogen-activated protein kinase 3", "ERK1"),
    gene(12550, "Cdh1", 10090, "cadherin 1", "E-cad", longer=("E-cadherin",)),
    gene(999, "CDH1", 9606, "cadherin 1", "CDHE"),
    gene(760, "CA2", 9606, "carbonic anhydrase 2", "CAII"),
    gene(815, "CAMK2A", 9606, "calcium/calmodulin dependent protein kinase II alpha", "CaMKII"),
    gene(5284, "PIGR", 9606, "polymeric immunoglobulin receptor"),
    gene(5241, "PGR", 9606, "progesterone receptor", "PR"),
    gene(10062, "NR1H3", 9606, "nuclear receptor subfamily 1 group H member 3", "LXRA"),
    *(gene(4085 + n, f"SMAD{n}", 9606, f"SMAD family member {n}") for n in (1, 5, 8)),
    *(gene(17124 + n, f"Smad{n}", 10090, f"SMAD family member {n}") for n in (1, 5, 8)),
]


def protein(ident: int | list[int], taxon: int, name: str, *short: str, alternative: tuple[str, ...] = ()) -> dict:
    return {
        "organism": {"taxonId": taxon},
        "proteinDescription": {
            "recommendedName": {"fullName": {"value": name}, "shortNames": [{"value": s} for s in short]},
            "alternativeNames": [{"fullName": {"value": a}} for a in alternative],
            "contains": [{"recommendedName": {"fullName": {"value": "Peptide P"}}}],
        },
        "uniProtKBCrossReferences": [
            {"database": "GeneID", "id": str(i)} for i in (ident if isinstance(ident, list) else [ident])
        ],
    }


PROTEINS = [
    protein(3459, 9606, "Interferon gamma receptor 1", "IFN-gamma receptor 1"),
    protein(3458, 9606, "Interferon gamma", "IFN-gamma"),
    protein([3553, 836], 9606, "Two-gene protein"),
]


def by_piece(text: str) -> list[str]:
    return [t.lower() for t in re.findall(r"\w+", text)]


def mygene(request) -> Response:
    """Like MyGene.info: names are compared piece by piece, so 'TNFalpha' does not find 'TNF-alpha'."""
    q = request.url.params["q"]
    clauses = re.findall(r"(\w+):\(([^)]*)\)", q)
    if not clauses and re.search(r'[/"():]', q):
        return Response(400)
    hits = []
    for g in GENES:
        for field, names in clauses:
            values = [g[field]] if isinstance(g[field], str) else g[field]
            for asked in re.findall(r'"([^"]*)"', names):
                pieces = by_piece(asked)
                held = [by_piece(v) for v in values]
                if g not in hits and any(h[i : i + len(pieces)] == pieces for h in held for i in range(len(h))):
                    hits.append(g)
    return Response(200, json={"hits": hits})


def mygene_by_id(request) -> Response:
    found = next((g for g in GENES if request.url.path.endswith("/" + g["entrezgene"])), None)
    return Response(200, json=found) if found else Response(404)


def uniprot(request) -> Response:
    asked = [by_piece(a) for a in re.findall(r'protein_name:"([^"]*)"', request.url.params["query"])]
    found = []
    for p in PROTEINS:
        held = by_piece(str(p["proteinDescription"]))
        if any(held[i : i + len(a)] == a for a in asked for i in range(len(held))):
            found.append(p)
    return Response(200, json={"results": found})


@pytest.fixture
def databases(knowledge_dir, fake_services):
    fake_services.get(url__regex=MYGENE).mock(side_effect=mygene)
    fake_services.get(url__regex=BY_ID).mock(side_effect=mygene_by_id)
    fake_services.get(url__regex=UNIPROT).mock(side_effect=uniprot)
    return fake_services


def searched(name: str) -> list[str]:
    async def go():
        client = GeneClient()
        try:
            return [c.label.split(":")[0] for c in await client.search(name)]
        finally:
            await client.aclose()

    return run(go())


def offered(name: str, text: str = "", *others: tuple[str, str]):
    async def go():
        engine = Engine(Settings())
        try:
            said = [Mention(text=t, kind=k, query=t) for t, k in [(name, "gene"), *others]]
            return (await engine.grounder.ground_many(said, text=text))[0]
        finally:
            await engine.aclose()

    return run(go())


def names(g) -> list[str]:
    return [c.label.split(":")[0] for c in g.candidates]


# ------------------------------------------------------------------ one name, many spellings
@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("IL-1\u03b2", "IL1-BETA"),
        ("cPLA2\u03b1", "cPLA2-alpha"),
        ("\u00b5-opioid receptor", "mu opioid receptor"),  # the micro sign, as it is often typed
        ("VEGF\u2011A", "VEGFA"),  # a dash that does not break
        ("caspase-3", "Caspase 3"),
    ],
)
def test_two_spellings_of_one_name(a, b):
    assert key(a) == key(b)


def test_names_that_only_look_alike_stay_apart():
    assert key("14-3-3") != key("1433") and key("IL-1 2") != key("IL-12")
    assert spellings("alphabet") == ["alphabet"]
    assert {"TNF-alpha", "TNFa"} <= set(spellings("TNF\u03b1"))


@pytest.mark.parametrize("symbol", ["PIGR", "MUT", "CHIP", "NUMB", "CHI3L1", "Chi3l1", "PI3K", "Gpi1", "RhoA", "Peta1"])
def test_letters_of_a_symbol_are_not_read_as_a_greek_letter(symbol):
    read = {key(s) for s in spellings(symbol)}
    assert read == {key(symbol)}


@pytest.mark.parametrize("name", ["TNF-epsilon", "TNF-eps\u0131lon", "TNF-EPS\u0130LON", "P\u017fI"])
def test_letters_that_only_fold_to_a_greek_letters_name_are_no_error(name):
    assert how_named([name], "TNF", "tumor necrosis factor", []) == 0 and spellings(name)


def test_how_a_gene_is_named():
    tnf = ("TNF", "tumor necrosis factor", ["TNF-alpha", "TNFA"])
    assert how_named(["tumor necrosis factor"], *tnf) == OFFICIAL and how_named(["TNF\u03b1"], *tnf) == OTHER_NAME
    assert how_named(["PKC-delta"], "PRKCD", "protein kinase C delta", ["PKCD"]) == BY_LETTER
    assert how_named(["TNF receptor"], *tnf) == 0
    assert symbol_and_name("Tnf (mouse): tumor: x") == ("Tnf", "tumor: x")


@pytest.mark.parametrize(
    ("said", "found"),
    [
        ("TARC/CCL17", ["TARC", "CCL17"]),
        ("ERK1/2", ["ERK1", "ERK2"]),
        ("Smad1/5/8", ["Smad1", "Smad5", "Smad8"]),
        ("C/EBP\u03b2", []),
        ("C57BL/6", []),
        ("Ca2+/CaMKII", ["CaMKII"]),  # an ion is no gene
        ("Na+/K+", []),
        ("CD4+/CD8+", ["CD4+", "CD8+"]),
        ("Ly6/PLAUR domain-containing protein 3", []),
    ],
)
def test_names_a_slash_joins(said, found):
    assert parts(said) == found


# ------------------------------------------------------------------ the gene search
@pytest.mark.parametrize(
    ("name", "first"),
    [
        ("IL-1\u03b2", ["IL1B (human)", "Il1b (mouse)"]),
        ("cPLA2\u03b1", ["PLA2G4A (human)"]),
        ("TARC/CCL17", ["CCL17 (human)", "Ccl17 (mouse)"]),  # both names are this gene's
        ("ERK1/2", ["MAPK3 (human)", "MAPK1 (human)"]),
        ("p38", ["MAPK14 (human)", "POLDIP2 (human)"]),  # more of its names say so
        ("caspase-3", ["CASP3 (human)", "Casp3 (mouse)"]),  # an alias of the mouse gene only
        ("Casp3", ["Casp3 (mouse)", "CASP3 (human)"]),  # written as the mouse gene is
        ("Ca2+/CaMKII", ["CAMK2A (human)"]),
        ("PIGR", ["PIGR (human)"]),
        ("LXR\u03b1", ["NR1H3 (human)"]),
    ],
)
def test_a_gene_is_found_as_papers_write_it(databases, name, first):
    assert searched(name) == first


def test_signs_of_the_query_language_are_not_read_as_such(databases):
    assert searched('IL-1(beta "') == ["IL1B (human)", "Il1b (mouse)"]
    assert searched('what: is/this? "') == [] and searched("  ") == []


def test_the_names_searched_for_are_among_those_shown(databases):
    many = gene(1, "ABC1", 9606, "abc", *[f"X{i}" for i in range(40)], "LATE")
    databases.get(url__regex=MYGENE).mock(return_value=Response(200, json={"hits": [many]}))

    async def go():
        client = GeneClient()
        try:
            return (await client.search("LATE"))[0]
        finally:
            await client.aclose()

    assert run(go()).synonyms[0] == "LATE"


def test_every_name_a_slash_joins_keeps_its_gene_in_each_species(databases):
    assert sorted(searched("Smad1/5/8")) == [
        f"{s}{n} ({of})" for s, of in (("SMAD", "human"), ("Smad", "mouse")) for n in (1, 5, 8)
    ]


def test_one_taxon_number_as_gene_species(databases):
    async def go():
        engine = Engine(Settings())
        try:
            engine.store.config["gene_species"] = 9606  # as YAML reads it
            return (await engine.grounder.ground_many([Mention(text="CASP3", kind="gene", query="CASP3")]))[0]
        finally:
            await engine.aclose()

    found = run(go())
    assert names(found)[0] == "CASP3 (human)" and not found.warnings


def test_a_very_long_phrase_is_not_asked_for_as_a_name(databases):
    route = databases.get(url__regex=MYGENE).mock(side_effect=mygene)
    before = route.call_count
    searched("word " * 150)
    assert route.call_count == before + 1 and len(str(route.calls.last.request.url)) < 2000


def test_a_greek_letter_written_as_a_latin_one_counts_in_the_ranking(databases):
    found = offered("LXR\u03b1").candidates[0]
    assert found.curie == "NCBIGene:10062" and found.score > 1


# ------------------------------------------------------------------ the protein's name
def test_a_proteins_name_gives_the_gene_that_makes_it(databases):
    found = offered("IFN-\u03b3")
    assert names(found)[0] == "IFNG (human)" and "uniprot_names" in found.candidates[0].source
    assert "IFNGR1 (human)" not in names(found)  # 'IFN-gamma receptor 1' only holds the name
    assert "IFN-gamma" in found.candidates[0].synonyms


def test_a_protein_of_two_genes_and_a_peptide_cut_from_one_give_none(databases):
    assert offered("Two-gene protein").candidates == [] and offered("Peptide P").candidates == []


def test_uniprot_is_not_asked_for_what_the_gene_search_answers(databases):
    route = databases.get(url__regex=UNIPROT).mock(side_effect=uniprot)
    before = route.call_count
    offered("IFNG")
    offered("IL-1\u03b2")  # both species have the name
    offered("TARC/CCL17")
    offered("ERK1/2")
    assert route.call_count == before


def test_uniprot_being_down_is_said_and_loses_nothing_else(databases):
    databases.get(url__regex=UNIPROT).mock(return_value=Response(403))
    found = offered("cPLA2\u03b1")
    assert names(found) == ["PLA2G4A (human)"] and not found.warnings
    assert any("uniprot_names" in n for n in found.helper_notes)


# ------------------------------------------------------------------ the gene of the text's species
def test_a_text_on_mice_gets_the_mouse_gene_first(databases):
    assert names(offered("IL-1\u03b2"))[0] == "IL1B (human)"
    assert names(offered("IL-1\u03b2", "IL-1\u03b2 rose in mice."))[0] == "Il1b (mouse)"
    assert names(offered("IL-1\u03b2", "", ("mouse liver", "anatomy")))[0] == "Il1b (mouse)"
    # Both are named, or only a reagent is: nothing says it is the mouse's.
    assert names(offered("IL-1\u03b2", "IL-1\u03b2 in patients and in mice."))[0] == "IL1B (human)"
    for reagent in ("goat anti-mouse IgG", "a mouse monoclonal antibody"):
        assert names(offered("IL-1\u03b2", f"IL-1\u03b2 was stained with {reagent}."))[0] == "IL1B (human)"


def test_the_first_of_gene_species_when_nothing_says_which(databases):
    assert names(offered("E-cadherin"))[0] == "Cdh1 (mouse)"  # no human gene is offered by this name here
    assert names(offered("Casp3"))[0] == "Casp3 (mouse)"


def test_the_text_species_gene_is_added_when_only_the_other_has_the_name(databases):
    pair = {"gene_id": "999", "symbol": "CDH1", "tax_id": "9606", "taxname": "Homo sapiens"}
    databases.get(url__regex=NCBI).mock(return_value=Response(200, json={"reports": [{"gene": pair}]}))
    found = offered("E-cadherin", "E-cadherin fell in patients.")
    assert names(found) == ["CDH1 (human)", "Cdh1 (mouse)"]
    assert found.candidates[0].source == "ncbi_orthologs" and not found.candidates[0].counterpart_of


def test_the_orthologue_not_being_looked_up_is_said(databases):
    databases.get(url__regex=NCBI).mock(return_value=Response(400))
    found = offered("E-cadherin", "E-cadherin fell in patients.")
    assert names(found) == ["Cdh1 (mouse)"]
    assert any("NCBIGene:12550" in n for n in found.helper_notes)
    assert [f[:2] for f in found._failed] == [("ncbi_orthologs", "counterparts")]


def test_the_added_gene_keeps_to_the_number_of_candidates(databases):
    pair = {"gene_id": "999", "symbol": "CDH1", "tax_id": "9606", "taxname": "Homo sapiens"}
    databases.get(url__regex=NCBI).mock(return_value=Response(200, json={"reports": [{"gene": pair}]}))

    async def go():
        engine = Engine(Settings())
        try:
            engine.store.config["candidates_per_mention"] = 1
            said = [Mention(text="E-cadherin", kind="gene", query="E-cadherin")]
            return (await engine.grounder.ground_many(said, text="E-cadherin fell in patients."))[0]
        finally:
            await engine.aclose()

    assert names(run(go())) == ["CDH1 (human)"]


def test_the_words_say_which_searched_species_is_meant_beside_another_animal(databases):
    text = "Rat aorta or human saphenous vein made IL-1\u03b2."
    assert names(offered("IL-1\u03b2", text, ("rat aorta", "anatomy")))[0] == "IL1B (human)"
    text = "Rat and mouse aorta made IL-1\u03b2."
    assert names(offered("IL-1\u03b2", text, ("rat aorta", "anatomy")))[0] == "Il1b (mouse)"


def test_what_a_person_said_of_a_gene_stands(databases):
    async def go():
        engine = Engine(Settings())
        try:
            engine.store.upsert_entry("IL-1\u03b2", "NCBIGene:3553", "confirmed", "curator", "gene", "IL1B (human)")
            said = [Mention(text="IL-1\u03b2", kind="gene", query="IL-1\u03b2")]
            return (await engine.grounder.ground_many(said, text="In mice."))[0]
        finally:
            await engine.aclose()

    assert names(run(go()))[0] == "IL1B (human)"


def test_the_species_words_of_a_text_leave_its_reagents_out():
    said = "Mice were stained with rabbit anti-human CD3 and human serum."
    assert species_of([], said).in_words == {10090}
    assert species_of([], "Mice showed higher serum levels; patients did not.").in_words == {10090, 9606}
    # A sample taken from an animal is of its species.
    assert species_of([], "IL-1\u03b2 was raised in mouse serum.").in_words == {10090}
    assert species_of([], "Cells grew with 10% mouse serum.").in_words == set()
