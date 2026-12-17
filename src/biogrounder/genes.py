"""Gene grounding through MyGene.info (no key needed). Returns NCBIGene IDs with HGNC / MGI xrefs."""

from __future__ import annotations

import asyncio
import re

import httpx

from . import record
from .genenames import OFFICIAL, how_named, key, parts, spelled, spellings
from .httpcache import RequestCache, client_limits
from .models import Candidate

_TAXA = {9606: "human", 10090: "mouse", 10116: "rat", 7955: "zebrafish", 7227: "fly", 6239: "worm"}


def _ids(obj, field: str) -> list[str]:
    """MyGene returns a dict, a list of dicts, or a bare value/list depending on the gene."""
    out: list[str] = []
    for item in obj if isinstance(obj, list) else [obj]:
        val = item.get(field) if isinstance(item, dict) else None
        out += [str(v) for v in (val if isinstance(val, list) else [val]) if v]
    return list(dict.fromkeys(out))[:3]


FIELDS = "symbol,name,taxid,entrezgene,MGI,HGNC,MIM,ensembl.gene,uniprot.Swiss-Prot,alias,other_names,summary"
LONGEST_NAME = 200  # letters; a longer phrase is no gene's name, and repeated in each spelling is too long to ask
NAMES_SHOWN = 12  # of a gene found by a search, those that match first
ASKED_FOR = 25  # genes with a name like the one searched; the database's own order says little among them


def _names(h: dict) -> list[str]:
    """The other names on a gene's record: its aliases, then its longer names."""
    out = []
    for field in ("alias", "other_names"):
        val = h.get(field) or []
        out += [val] if isinstance(val, str) else [str(v) for v in val]
    return list(dict.fromkeys(out))


def _any_of(names: list[str]) -> str:
    """The names as one clause of the search's query language, each a phrase: ("IL-1beta" OR "IL1-beta")."""
    return "(" + " OR ".join('"' + re.sub(r'([\\"])', r"\\\1", n) + '"' for n in names) + ")"


def _words(text: str) -> str:
    """Free text without what the query language would read as its own signs."""
    plain = re.sub(r'[+=&|><!(){}\[\]^"~*?:\\/]', " ", text)
    return " ".join(w.lower() if w in ("AND", "OR", "NOT") else w for w in plain.split())


class GeneClient:
    def __init__(self, base_url: str = "https://mygene.info/v3", timeout: float = 30.0):
        self.base = base_url.rstrip("/")
        self._client = httpx.AsyncClient(timeout=timeout, limits=client_limits())
        self._cache = RequestCache()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _ask(self, path: str, params: dict) -> dict:
        """One question to MyGene.info. {} when it has no such gene (404), or when it cannot read a query (it
        answers 400 to a phrase that is not valid in its query language); anything else that goes wrong is
        raised, so that it is not remembered as "no such gene"."""

        async def call() -> dict:
            r = await self._send(f"{self.base}{path}", params=params)
            if r.status_code == 404 or (r.status_code == 400 and path == "/query"):
                return {}
            r.raise_for_status()
            try:
                return r.json()
            except ValueError as exc:
                raise httpx.DecodingError("the answer is not JSON", request=r.request) from exc

        shown = {k: v for k, v in params.items() if k != "fields"}
        key = (path, tuple(sorted(params.items())))
        return await record.lookup(
            "mygene", record.asked(path, shown), self._cache.come_from(key), lambda: self._cache.get(key, call)
        )

    async def _send(self, url: str, params: dict | None = None) -> httpx.Response:
        """GET with two retries on a dropped connection, a server error or "too many requests", so a hiccup is
        not mistaken for 'gene not found'."""
        for attempt in range(3):
            try:
                r = await self._client.get(url, params=params)
                if (r.status_code < 500 and r.status_code != 429) or attempt == 2:
                    return r
            except httpx.TransportError:
                if attempt == 2:
                    raise
            await asyncio.sleep(1.0 * (attempt + 1))
        raise httpx.TransportError("unreachable")

    async def get(self, curie: str) -> Candidate | None:
        """Look one gene up by NCBIGene CURIE."""
        gene_id = curie.split(":", 1)[-1]
        if not gene_id.isdigit():
            return None
        # Errors propagate: an outage must not look like "this gene does not exist". Only a 404 means that.
        h = await self._ask(f"/gene/{gene_id}", {"fields": FIELDS})
        return self._to_candidate(h, 0) if h.get("entrezgene") else None

    def _to_candidate(self, h: dict, rank: int, wanted: tuple[str, ...] = ()) -> Candidate:
        organism = _TAXA.get(h.get("taxid"), f"taxon {h.get('taxid')}")
        xrefs = []
        if h.get("HGNC"):
            xrefs.append(f"HGNC:{h['HGNC']}")
        if h.get("MGI"):
            xrefs.append(str(h["MGI"]))
        if h.get("MIM"):
            xrefs.append(f"OMIM:{h['MIM']}")
        for ens in _ids(h.get("ensembl"), "gene"):
            xrefs.append(f"ENSEMBL:{ens}")
        for acc in _ids(h.get("uniprot"), "Swiss-Prot"):
            xrefs.append(f"UniProtKB:{acc}")
        names = _names(h)
        if wanted:  # those the search was for come first: a list cut short must not lose them
            names = sorted(names, key=lambda n: not how_named(wanted, "", "", [n]))[:NAMES_SHOWN]
        return Candidate(
            curie=f"NCBIGene:{h['entrezgene']}",
            label=f"{h.get('symbol', '')} ({organism}): {h.get('name', '')}",
            ontology="ncbigene",
            definition=(h.get("summary") or "")[:400],
            synonyms=names[:30],
            xrefs=xrefs,
            score=1.0 / (1 + rank),
            source="mygene",
        )

    async def query_one(self, q: str) -> Candidate | None:
        """One gene for a fielded query such as 'ensembl.gene:ENSG00000116044' or 'HGNC:7782'."""
        found = await self._ask("/query", {"q": q, "fields": FIELDS, "size": 1})
        hits = [h for h in found.get("hits", []) if h.get("entrezgene")]
        return self._to_candidate(hits[0], 0) if hits else None

    async def search(self, query: str, species: str = "human,mouse", rows: int = 5) -> list[Candidate]:
        """The genes of this name, by symbol, full name or another name, in any usual spelling ('IL-1β' is
        IL1-BETA; 'Nrf2' is an alias of NFE2L2); then those of the names a slash joins; and only when there is
        none, the best matches on the words."""
        q = query.strip()
        if not q:
            return []
        species = str(species)  # YAML reads a lone taxon, 9606, as a number
        wanted = (q,)
        hits = await self._named(q, species) if len(q) <= LONGEST_NAME else []
        if not hits and (apart := parts(q)):
            wanted = tuple(apart)
            found = await asyncio.gather(*(self._named(p, species) for p in apart))
            times: dict[str, int] = {}
            for h in (h for group in found for h in group):
                times[str(h["entrezgene"])] = times.get(str(h["entrezgene"]), 0) + 1
            # In turns, so that each name has its gene; first the gene that more than one of them names.
            unique: dict[str, dict] = {}
            for i in range(max(map(len, found))):
                for h in (g[i] for g in found if i < len(g)):
                    unique.setdefault(str(h["entrezgene"]), h)
            hits = sorted(unique.values(), key=lambda h: -times[str(h["entrezgene"])])
            rows = max(rows, len(apart) * len(species.split(",")))
        if not hits and (words := _words(spelled(q))):
            params = {"q": words, "species": species, "fields": FIELDS, "size": rows}
            hits = [h for h in (await self._ask("/query", params)).get("hits", []) if h.get("entrezgene")]
        return [self._to_candidate(h, rank, wanted) for rank, h in enumerate(hits[:rows])]

    async def _named(self, name: str, species: str) -> list[dict]:
        """The genes that have this very name, best first: by its symbol or full name before another name, and
        among equals the one more of whose names contain it (of the genes once called 'p38', MAPK14 is 'p38 MAP
        kinase' and 'p38alpha' besides). One gene's human and mouse forms stay together."""
        ways = spellings(name)
        clauses = [
            f"symbol:{_any_of(ways)} OR alias:{_any_of(ways)}",
            f"name:{_any_of(ways[:3])} OR other_names:{_any_of(ways[:3])}",
        ]
        shown = {"species": species, "fields": FIELDS, "size": ASKED_FOR}
        # Errors propagate: an outage must not look like "no such gene".
        answers = await asyncio.gather(*(self._ask("/query", {"q": c, **shown}) for c in clauses))
        found = {str(h["entrezgene"]): h for a in reversed(answers) for h in a.get("hits", []) if h.get("entrezgene")}
        k = key(name)
        contains = re.compile(rf"(?<![^\W\d_]){re.escape(k)}(?!\d)")
        ranked: list[tuple[tuple, dict]] = []
        for n, h in enumerate(found.values()):
            symbol, others = str(h.get("symbol") or ""), _names(h)
            fit = how_named((name,), symbol, str(h.get("name") or ""), others)
            if fit:
                times = sum(bool(contains.search(key(x))) for x in (symbol, str(h.get("name") or ""), *others))
                # 'Hoxa1' is how the mouse gene is written, 'HOXA1' the human one.
                ranked.append(((-fit, -(fit == OFFICIAL and symbol == name), -times, n), h))
        ranked.sort(key=lambda r: r[0])
        # How many names a gene has on record differs by species: it is compared within each, and they take turns,
        # in the order of gene_species.
        order = [s.strip().lower() for s in species.split(",")]
        place: dict[int, int] = {}
        turns = []
        for (fit, case, _, n), h in ranked:
            taxon = h.get("taxid")
            at = place[taxon] = place.get(taxon, -1) + 1
            of = next((i for i, s in enumerate(order) if s in (_TAXA.get(taxon), str(taxon))), len(order))
            turns.append(((fit, case, at, of, n), h))
        ranked = sorted(turns, key=lambda r: r[0])
        first: dict[str, int] = {}
        for n, (_, h) in enumerate(ranked):
            first.setdefault(str(h.get("symbol")).casefold(), n)
        return [h for _, h in sorted(ranked, key=lambda r: first[str(r[1].get("symbol")).casefold()])]
