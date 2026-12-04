"""Gene grounding through MyGene.info (no key needed). Returns NCBIGene IDs with HGNC / MGI xrefs."""

from __future__ import annotations

import asyncio

import httpx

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


class GeneClient:
    def __init__(self, base_url: str = "https://mygene.info/v3", timeout: float = 30.0):
        self.base = base_url.rstrip("/")
        self._client = httpx.AsyncClient(timeout=timeout, limits=client_limits())
        self._cache: dict[str, list[Candidate]] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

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
            hit = self._cache[f"id:{gene_id}"]
            return hit[0].model_copy() if hit else None
        try:
            r = await self._send(
                f"{self.base}/gene/{gene_id}",
                params={
                    "fields": "symbol,name,taxid,entrezgene,MGI,HGNC,MIM,ensembl.gene,uniprot.Swiss-Prot,alias,summary"
                },
            )
            if r.status_code == 404:
                return None
            r.raise_for_status()
            h = r.json()
        except httpx.HTTPError:
            return None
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
            hit = self._cache[key]
            return hit[0].model_copy() if hit else None
        try:
            r = await self._send(
                f"{self.base}/query",
                params={
                    "q": q,
                    "fields": "symbol,name,taxid,entrezgene,MGI,HGNC,MIM,ensembl.gene,uniprot.Swiss-Prot,alias,summary",
                    "size": 1,
                },
            )
            r.raise_for_status()
            hits = [h for h in r.json().get("hits", []) if h.get("entrezgene")]
        except httpx.HTTPError:
            return None
        cands = [self._to_candidate(hits[0], 0)] if hits else []
        self._cache[key] = cands
        return cands[0].model_copy() if cands else None

    async def search(self, query: str, species: str = "human,mouse", rows: int = 5) -> list[Candidate]:
        key = f"{query}|{species}|{rows}"
        if key in self._cache:
            return self._cache[key]
        q = query.strip()
        params = {
            "species": species,
            "fields": "symbol,name,taxid,entrezgene,MGI,HGNC,MIM,ensembl.gene,uniprot.Swiss-Prot,alias,summary",
            "size": rows,
        }
        # A bare token that looks like a gene name is tried as an official symbol, then as an alias
        # (e.g. 'Nrf2' is an alias of NFE2L2), and only then as free text.
        looks_like_symbol = bool(q) and " " not in q and len(q) <= 15
        attempts = ([f"symbol:{q}", f"alias:{q}"] if looks_like_symbol else []) + [q]
        hits: list = []
        try:
            for attempt in attempts:
                r = await self._send(f"{self.base}/query", params={**params, "q": attempt})
                r.raise_for_status()
                hits = r.json().get("hits", [])
                if hits:
                    break
        except httpx.HTTPError:
            return []
        out: list[Candidate] = []
        for rank, h in enumerate(hits):
            if h.get("entrezgene"):
                out.append(self._to_candidate(h, rank))
        self._cache[key] = out
        return out
