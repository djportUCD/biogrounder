"""Client for EBI's Ontology Lookup Service (OLS4): the live source of ontology terms.

No terms are stored in this project. Every label, synonym, definition and cross-reference
comes from OLS at query time, so the service tracks MONDO / DO / GO / HPO releases on its own.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import Field

from . import record
from .httpcache import RequestCache, client_limits
from .models import Candidate
from .textsim import normalize

_SEARCH_FIELDS = "iri,label,obo_id,ontology_name,ontology_prefix,description,synonym,type,is_obsolete"


def curie_prefix(curie: str) -> str:
    return curie.split(":", 1)[0] if ":" in curie else ""


def ontology_for_curie(curie: str) -> str:
    """MONDO:0005015 -> 'mondo'. OLS ontology ids are the lower-cased OBO prefix."""
    return curie_prefix(curie).lower()


class TermDetail(Candidate):
    obsolete: bool = False
    replaced_by: str | None = None
    iri: str = ""
    related: list[dict] = Field(
        default_factory=list,
        description="Linked terms the source itself records (a cell line's species, tissue and donor's disease).",
    )
    subsets: list[str] = Field(
        default_factory=list, description="The ontology's subsets the term is in (GO's gocheck_do_not_annotate, ...)."
    )
    namespace: str = Field(default="", description="Its OBO namespace: for GO, the branch it is in.")


class OLSClient:
    def __init__(self, base_url: str = "https://www.ebi.ac.uk/ols4", timeout: float = 30.0):
        self.base = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            timeout=timeout, limits=client_limits(), headers={"Accept": "application/json"}
        )
        self._cache = RequestCache()
        self._sem = asyncio.Semaphore(4)  # be polite to a free public service

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, params: dict[str, Any]) -> Any:
        key = (path, tuple(sorted(params.items())))
        return await record.lookup(
            "ols",
            record.asked(path, params),
            self._cache.come_from(key),
            lambda: self._cache.get(key, lambda: self._fetch(path, params)),
        )

    async def _fetch(self, path: str, params: dict[str, Any]) -> Any:
        for attempt in range(3):
            try:
                async with self._sem:  # held for the request only, not during the back-off
                    r = await self._client.get(f"{self.base}{path}", params=params)
                if r.status_code == 404:
                    return None
                r.raise_for_status()
                try:
                    return r.json()
                except ValueError as exc:  # an error page with status 200: no answer, not "nothing found"
                    raise httpx.DecodingError("the answer is not JSON", request=r.request) from exc
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                status = getattr(getattr(exc, "response", None), "status_code", 0)
                if attempt == 2 or (400 <= status < 500 and status != 429):
                    raise
                await asyncio.sleep(1.5 * (attempt + 1))
        return None

    @staticmethod
    def _doc_to_candidate(doc: dict) -> Candidate | None:
        curie = doc.get("obo_id") or ""
        if not curie:
            short = doc.get("short_form", "")
            curie = short.replace("_", ":", 1) if "_" in short else ""
        if not curie:
            return None
        desc = doc.get("description") or []
        if isinstance(desc, str):
            desc = [desc]
        # DO prefixes some definitions with provenance notes like "OMIM mapping confirmed by DO."
        desc = [d for d in desc if "mapping confirmed" not in d] or desc
        return Candidate(
            curie=curie,
            label=doc.get("label") or "",
            ontology=doc.get("ontology_name") or ontology_for_curie(curie),
            definition=(desc[0] if desc else "")[:600],
            synonyms=list(dict.fromkeys(doc.get("synonym") or []))[:12],
        )

    async def search(self, query: str, ontologies: list[str], rows: int = 10) -> list[Candidate]:
        """Exact label or synonym matches first, then the relevance search over labels and synonyms (all fields
        if that finds nothing). The relevance ranking alone can miss the plain term behind a short, common word:
        'neurons' brings back a hundred kinds of neuron before 'neuron', 'DNA' a page of DNA-enzyme inhibitors."""
        if not query.strip() or not ontologies:
            return []
        exact = await self._exact(query, ontologies)
        base = {
            "q": query,
            "ontology": ",".join(ontologies),
            "rows": rows,
            "type": "class",
            "local": "true",
            "obsoletes": "false",
            "fieldList": _SEARCH_FIELDS,
        }
        data = await self._get("/api/search", {**base, "queryFields": "label,synonym"})
        docs = (data or {}).get("response", {}).get("docs", [])
        if not docs:
            data = await self._get("/api/search", base)
            docs = (data or {}).get("response", {}).get("docs", [])
        out: list[Candidate] = []
        seen: set[str] = set()
        for doc in [*exact, *docs]:
            cand = self._doc_to_candidate(doc)
            if cand and cand.curie not in seen:
                seen.add(cand.curie)
                cand.score = 1.0 / (1 + len(out))  # rank among distinct terms
                out.append(cand)
        return out[:rows]

    async def _exact(self, query: str, ontologies: list[str]) -> list[dict]:
        """Terms whose label or a synonym is exactly the phrase (or its singular), for phrases of up to 4 words."""
        if len(query.split()) > 4:
            return []
        phrases = [query.strip()]
        if not any(len(w) > 1 and w.isupper() for w in query.split()):  # "SARS" is not the plural of "sar"
            phrases = list(dict.fromkeys([*phrases, normalize(query)]))
        params = {
            "ontology": ",".join(ontologies),
            "rows": 5,
            "type": "class",
            "local": "true",
            "obsoletes": "false",
            "exact": "true",
            "queryFields": "label,synonym",
            "fieldList": _SEARCH_FIELDS,
        }
        found = await asyncio.gather(
            *(self._get("/api/search", {**params, "q": p}) for p in phrases if p), return_exceptions=True
        )
        docs: list[dict] = []
        for data in found:
            if not isinstance(data, BaseException):  # the relevance search still runs; its errors are reported
                docs += (data or {}).get("response", {}).get("docs", [])
        return docs

    async def get_term(self, curie: str) -> TermDetail | None:
        """Look up one term by CURIE in its defining ontology, with cross-references."""
        onto = ontology_for_curie(curie)
        if not onto:
            return None
        data = await self._get(f"/api/ontologies/{onto}/terms", {"obo_id": curie})
        terms = (data or {}).get("_embedded", {}).get("terms", [])
        if not terms:
            # Some ontologies' OLS ids differ from their prefix; try the global endpoint.
            data = await self._get("/api/terms", {"obo_id": curie})
            terms = (data or {}).get("_embedded", {}).get("terms", [])
        if not terms:
            return None
        term = next((t for t in terms if t.get("is_defining_ontology")), terms[0])
        ann = term.get("annotation") or {}
        xrefs = list(ann.get("database_cross_reference") or [])
        for x in term.get("obo_xref") or []:
            if x.get("database") and x.get("id"):
                cx = f"{x['database']}:{x['id']}" if not str(x["id"]).startswith(x["database"]) else str(x["id"])
                if cx not in xrefs:
                    xrefs.append(cx)
        desc = term.get("description") or []
        if isinstance(desc, str):
            desc = [desc]
        replaced = term.get("term_replaced_by")
        return TermDetail(
            curie=term.get("obo_id") or curie,
            label=term.get("label") or "",
            ontology=term.get("ontology_name") or onto,
            definition=(desc[0] if desc else "")[:800],
            synonyms=list(dict.fromkeys(term.get("synonyms") or []))[:20],
            xrefs=xrefs,
            obsolete=bool(term.get("is_obsolete")),
            replaced_by=replaced if isinstance(replaced, str) else None,
            iri=term.get("iri") or "",
            subsets=[str(s) for s in term.get("in_subset") or []],
            namespace=str((ann.get("has_obo_namespace") or [""])[0]),
        )

    async def _related(self, curie: str, relation: str) -> set[str]:
        """IDs of a term's hierarchicalParents or hierarchicalAncestors (is_a and part_of), page by page."""
        term = await self.get_term(curie)
        if term is None or not term.iri:
            return set()
        iri = quote(quote(term.iri, safe=""), safe="")  # OLS wants the IRI encoded twice in the path
        out: set[str] = set()
        for page in range(6):
            data = await self._get(
                f"/api/ontologies/{term.ontology}/terms/{iri}/{relation}", {"size": 200, "page": page}
            )
            for t in (data or {}).get("_embedded", {}).get("terms", []):
                if t.get("obo_id"):
                    out.add(t["obo_id"])
            if page + 1 >= ((data or {}).get("page") or {}).get("totalPages", 0):
                break
        return out

    async def ancestors(self, curie: str) -> set[str]:
        return await self._related(curie, "hierarchicalAncestors")

    async def parents(self, curie: str) -> set[str]:
        return await self._related(curie, "hierarchicalParents")

    async def crosswalk(self, curie: str, target_prefix: str) -> list[str]:
        """Equivalent IDs in another ontology, e.g. MONDO:0010679 -> ['DOID:11723'].

        Direct: read the term's own cross-references. Reverse (e.g. DOID -> MONDO, where DO does
        not cross-reference MONDO): search the target ontology by label and keep only hits whose
        own cross-references point back at the source ID.
        """
        target = target_prefix.upper().rstrip(":")
        term = await self.get_term(curie)
        if term is None:
            return []
        direct = [x for x in term.xrefs if curie_prefix(x).upper() == target]
        if direct:
            return direct
        hits = await self.search(term.label, [target.lower()], rows=5)
        verified: list[str] = []
        for hit in hits:
            other = await self.get_term(hit.curie)
            if other and curie in other.xrefs:
                verified.append(other.curie)
        return verified
