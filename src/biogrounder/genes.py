"""Gene grounding through MyGene.info (no key needed). Returns NCBIGene IDs with HGNC / MGI xrefs."""

from __future__ import annotations

import asyncio

import httpx

from . import record
from .httpcache import client_limits
from .models import Candidate

_TAXA = {9606: "human", 10090: "mouse", 10116: "rat", 7955: "zebrafish", 7227: "fly", 6239: "worm"}


def _ids(obj, field: str) -> list[str]:
    """MyGene returns a dict, a list of dicts, or a bare value/list depending on the gene."""
    out: list[str] = []
    for item in obj if isinstance(obj, list) else [obj]:
        val = item.get(field) if isinstance(item, dict) else None
        out += [str(v) for v in (val if isinstance(val, list) else [val]) if v]
    return list(dict.fromkeys(out))[:3]


FIELDS = "symbol,name,taxid,entrezgene,MGI,HGNC,MIM,ensembl.gene,uniprot.Swiss-Prot,alias,summary"


class GeneClient:
    def __init__(self, base_url: str = "https://mygene.info/v3", timeout: float = 30.0):
        self.base = base_url.rstrip("/")
        self._client = httpx.AsyncClient(timeout=timeout, limits=client_limits())
        self._cache: dict[str, list[Candidate]] = {}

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
        return await record.lookup("mygene", record.asked(path, shown), "the source", call)

    def _kept(self, key: str, path: str, **what) -> list[Candidate]:
        hit = self._cache[key]
        record.write(
            "lookup",
            source="mygene",
            asked=record.asked(path, what),
            answer_from="memory",
            answered=True,
            hits=len(hit),
        )
        return hit

    async def _send(self, url: str, params: dict | None = None) -> httpx.Response:
        """GET with two retries on a dropped connection or a server error, so a hiccup is not
        mistaken for 'gene not found'."""
        for attempt in range(3):
            try:
                r = await self._client.get(url, params=params)
                if r.status_code < 500 or attempt == 2:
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
        if f"id:{gene_id}" in self._cache:
            hit = self._kept(f"id:{gene_id}", f"/gene/{gene_id}")
            return hit[0].model_copy() if hit else None
        # Errors propagate: an outage must not look like "this gene does not exist". Only a 404 means that.
        h = await self._ask(f"/gene/{gene_id}", {"fields": FIELDS})
        if not h.get("entrezgene"):
            self._cache[f"id:{gene_id}"] = []
            return None
        cand = self._to_candidate(h, 0)
        self._cache[f"id:{gene_id}"] = [cand]
        return cand.model_copy()

    def _to_candidate(self, h: dict, rank: int) -> Candidate:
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
        alias = h.get("alias") or []
        if isinstance(alias, str):
            alias = [alias]
        return Candidate(
            curie=f"NCBIGene:{h['entrezgene']}",
            label=f"{h.get('symbol', '')} ({organism}): {h.get('name', '')}",
            ontology="ncbigene",
            definition=(h.get("summary") or "")[:400],
            synonyms=alias[:8],
            xrefs=xrefs,
            score=1.0 / (1 + rank),
            source="mygene",
        )

    async def query_one(self, q: str) -> Candidate | None:
        """One gene for a fielded query such as 'ensembl.gene:ENSG00000116044' or 'HGNC:7782'."""
        key = f"q1:{q}"
        if key in self._cache:
            hit = self._kept(key, "/query", q=q)
            return hit[0].model_copy() if hit else None
        found = await self._ask("/query", {"q": q, "fields": FIELDS, "size": 1})
        hits = [h for h in found.get("hits", []) if h.get("entrezgene")]
        cands = [self._to_candidate(hits[0], 0)] if hits else []
        self._cache[key] = cands
        return cands[0].model_copy() if cands else None

    async def search(self, query: str, species: str = "human,mouse", rows: int = 5) -> list[Candidate]:
        key = f"{query}|{species}|{rows}"
        if key in self._cache:
            return self._kept(key, "/query", q=query, species=species)
        q = query.strip()
        params = {
            "species": species,
            "fields": FIELDS,
            "size": rows,
        }
        # A bare token that looks like a gene name is tried as an official symbol, then as an alias
        # (e.g. 'Nrf2' is an alias of NFE2L2), and only then as free text.
        looks_like_symbol = bool(q) and " " not in q and len(q) <= 15
        attempts = ([f"symbol:{q}", f"alias:{q}"] if looks_like_symbol else []) + [q]
        hits: list = []
        for attempt in attempts:  # errors propagate: an outage must not look like "no such gene"
            hits = (await self._ask("/query", {"q": attempt, **params})).get("hits", [])
            if hits:
                break
        out: list[Candidate] = []
        for rank, h in enumerate(hits):
            if h.get("entrezgene"):
                out.append(self._to_candidate(h, rank))
        self._cache[key] = out
        return out
