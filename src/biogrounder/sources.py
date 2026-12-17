"""Outside services the MCP can ask for help, described in knowledge/sources.yaml.

Each source is an adapter (how to call it) plus a catalogue entry (what it is good for). Adapters
turn a service's answer into Candidates: an ID, a label, synonyms and cross-references. Nothing a
helper returns is trusted on its own: candidates are only kept if they belong to an ontology the
concept kind allows, and every chosen ID is verified afterwards.

Adapters only know each API's request and response shape. What to search, for which kinds, with
which parameters, lives in the YAML.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import hashlib
import io
import json
import re
import time
from collections.abc import Callable, Collection
from importlib.resources import files
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

from . import credentials, record
from .genenames import OFFICIAL, how_named, likeness, parts, spellings, symbol_and_name
from .genes import GeneClient
from .httpcache import RequestCache, client_limits
from .knowledge import KnowledgeStore, _atomic_write, _load_yaml
from .models import Candidate, Counterpart, Hint
from .ols import OLSClient, TermDetail, curie_prefix
from .species import searched_taxa
from .textsim import fold, jaccard, normalize

_TAG = re.compile(r"<[^>]+>")
_IRI_ID = re.compile(r"[/#]([A-Za-z][A-Za-z0-9]*)_([A-Za-z0-9]+)$")


class KeySpec(BaseModel):
    env: str | None = None
    required: bool = False
    how_to_get: str = ""


class SourceSpec(BaseModel):
    id: str
    name: str = ""
    adapter: str
    enabled: bool = True
    url: str = ""
    docs: str = ""
    helps_with: str = ""
    good_for: list[str] = Field(default_factory=list)
    not_for: list[str] = Field(default_factory=list)
    kinds: list[str] = Field(default_factory=list)
    returns: list[str] = Field(default_factory=list)
    own_ids: list[str] = Field(default_factory=list)
    rate_limit: float = 3.0
    key: KeySpec | None = None
    terms: str = ""
    notes: str = ""
    params: dict[str, Any] = Field(default_factory=dict)

    def covers(self, kind: str) -> bool:
        return "all" in self.kinds or kind in self.kinds

    def owns(self, curie: str) -> bool:
        p = curie_prefix(curie).lower()
        return bool(p) and p in {o.lower() for o in self.own_ids}


class SourceError(RuntimeError):
    pass


class Partial(list):
    """What a source found, when a part of the question got no answer: `why`, and what is `missing` for it.
    What was found is kept, and the caller says the rest, so that it is not taken for all there is."""

    def __init__(self, found: list, why: object, missing: str = ""):
        super().__init__(found)
        self.why = str(why) if isinstance(why, SourceError) else type(why).__name__
        self.missing = missing


def _dig(obj: Any, path: str | None) -> Any:
    """'a.b.0.c' -> obj['a']['b'][0]['c']; None if any step is missing."""
    if not path:
        return None
    for part in path.split("."):
        if obj is None:
            return None
        if isinstance(obj, list):
            if part.isdigit() and int(part) < len(obj):
                obj = obj[int(part)]
            else:
                return None
        elif isinstance(obj, dict):
            obj = obj.get(part)
        else:
            return None
    return obj


def _as_list(x: Any) -> list:
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def iri_to_curie(iri: str) -> str | None:
    """http://purl.obolibrary.org/obo/MONDO_0010679 -> MONDO:0010679 (also ...bao#BAO_0002167)."""
    m = _IRI_ID.search(iri or "")
    return f"{m.group(1).upper()}:{m.group(2)}" if m else None


_CLOSING: set[asyncio.Task] = set()  # old clients being closed in the background


# ====================================================================== adapters
class Adapter:
    """Shared plumbing: one HTTP client, a polite rate limit, retries and a cache."""

    def __init__(self, spec: SourceSpec, timeout: float, key: str | None = None):
        self.spec = spec
        self.key = key
        self.base = spec.url.rstrip("/")
        self._client = httpx.AsyncClient(
            timeout=timeout, follow_redirects=True, limits=client_limits(), headers={"Accept": "application/json"}
        )
        self._cache = RequestCache()
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._interval = 1.0 / max(spec.rate_limit, 0.1)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        data: dict | None = None,
        headers: dict | None = None,
        text: bool = False,
        json_body: Any = None,
    ) -> Any:
        key = (
            method,
            url,
            tuple(sorted((params or {}).items())),
            tuple(sorted((data or {}).items())),
            text,
            json.dumps(json_body, sort_keys=True) if json_body is not None else None,
        )
        return await record.lookup(
            self.spec.id,
            record.asked(
                url.removeprefix(self.base) or url, params, data, json_body if isinstance(json_body, dict) else None
            ),
            self._cache.come_from(key),
            lambda: self._cache.get(key, lambda: self._fetch(method, url, params, data, headers, text, json_body)),
        )

    async def _fetch(
        self,
        method: str,
        url: str,
        params: dict | None,
        data: dict | None,
        headers: dict | None,
        text: bool,
        json_body: Any = None,
    ) -> Any:
        result: Any = None
        for attempt in range(3):
            async with self._lock:  # space requests out to respect the service's rate limit
                wait = self._last + self._interval - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last = time.monotonic()
            try:
                r = await self._client.request(method, url, params=params, data=data, headers=headers, json=json_body)
                if r.status_code == 404:
                    result = None
                    break
                if r.status_code in (401, 403):
                    raise SourceError(f"{self.spec.id}: access refused ({r.status_code}); check its API key")
                r.raise_for_status()
                try:
                    result = r.text if text else r.json()
                except ValueError as exc:
                    raise SourceError(f"{self.spec.id}: the answer is not JSON") from exc
                break
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                status = getattr(getattr(exc, "response", None), "status_code", 0)
                if attempt == 2 or (400 <= status < 500 and status != 429):
                    raise SourceError(f"{self.spec.id}: {type(exc).__name__} {status or ''}".strip()) from exc
                await asyncio.sleep(1.5 * (attempt + 1))
        return result

    async def _get(self, path: str, params: dict | None = None, headers: dict | None = None) -> Any:
        url = path if path.startswith("http") else f"{self.base}{path}"
        return await self._request("GET", url, params=params, headers=headers)

    # Subclasses implement what they support.
    can_annotate = False
    slow = False  # True: queued service, minutes not seconds (run in the background)

    async def search(self, query: str, kind: str, limit: int = 5) -> list[Candidate]:
        return []

    async def get(self, curie: str) -> TermDetail | None:
        return None

    async def annotate(self, text: str) -> list[Hint]:
        return []


class OLSAdapter(Adapter):
    """Wraps the existing OLS client so the AI can ask it directly through ask_source."""

    def __init__(self, spec, timeout, ols: OLSClient, store: KnowledgeStore):
        super().__init__(spec, timeout)
        self.ols, self.store = ols, store

    async def search(self, query, kind, limit=5):
        outside = {  # IDs another source is the authority for (Reactome, Cellosaurus): not in OLS
            o.lower()
            for raw in self.store.list_sources_raw()
            if raw.get("adapter") not in CORE
            for o in raw.get("own_ids") or []
        }
        ontos = [o for o in self.store.ontologies_for(kind) if o != "ncbigene" and o.lower() not in outside]
        return await self.ols.search(query, ontos, rows=limit)

    async def get(self, curie):
        return await self.ols.get_term(curie)


class MyGeneAdapter(Adapter):
    def __init__(self, spec, timeout, genes: GeneClient, store: KnowledgeStore):
        super().__init__(spec, timeout)
        self.genes, self.store = genes, store

    async def search(self, query, kind, limit=5):
        return await self.genes.search(query, species=self.store.config.get("gene_species", "human,mouse"), rows=limit)

    async def get(self, curie):
        c = await self.genes.get(curie)
        return TermDetail(**c.model_dump()) if c else None


class MyDiseaseAdapter(Adapter):
    FIELDS = "mondo.mondo,mondo.label,mondo.definition,mondo.synonym,mondo.xrefs"

    @staticmethod
    def _hit(h: dict, rank: int) -> Candidate | None:
        m = h.get("mondo")
        m = m[0] if isinstance(m, list) and m else m
        if not isinstance(m, dict) or not str(m.get("mondo", "")).startswith("MONDO:"):
            return None
        syn = m.get("synonym") or []
        if isinstance(syn, dict):
            syn = [s for v in syn.values() for s in _as_list(v)]
        xrefs = []
        for db, ids in (m.get("xrefs") or {}).items():
            for x in _as_list(ids):
                x = str(x)
                xrefs.append(x if ":" in x else f"{db.upper()}:{x}")
        return Candidate(
            curie=m["mondo"],
            label=m.get("label") or "",
            ontology="mondo",
            definition=str(m.get("definition") or "")[:600],
            synonyms=[str(s) for s in syn][:12],
            xrefs=xrefs[:20],
            score=1.0 / (1 + rank),
            source="mydisease",
        )

    async def search(self, query, kind, limit=5):
        data = await self._get("/query", {"q": query, "fields": self.FIELDS, "size": limit})
        return [c for i, h in enumerate((data or {}).get("hits", [])) if (c := self._hit(h, i))]

    async def mondo_for_xref(self, db: str, ident: str) -> Candidate | None:
        """Bridge another vocabulary's ID (e.g. MeSH D020388) to MONDO."""
        data = await self._get("/query", {"q": f"mondo.xrefs.{db}:{ident}", "fields": self.FIELDS, "size": 1})
        hits = (data or {}).get("hits", [])
        return self._hit(hits[0], 0) if hits else None


class MonarchAdapter(Adapter):
    async def search(self, query, kind, limit=5):
        params = {"q": query, "limit": limit}
        category = (self.spec.params.get("categories") or {}).get(kind)
        if category:
            params["category"] = category
        data = await self._get("/search", params)
        out = []
        for i, it in enumerate((data or {}).get("items", [])):
            if not it.get("id"):
                continue
            out.append(
                Candidate(
                    curie=it["id"],
                    label=it.get("name") or "",
                    ontology=curie_prefix(it["id"]).lower(),
                    definition=str(it.get("description") or "")[:600],
                    synonyms=_as_list(it.get("synonym"))[:12],
                    xrefs=_as_list(it.get("xref"))[:20],
                    score=1.0 / (1 + i),
                    source="monarch",
                )
            )
        return out

    async def entity(self, curie: str) -> dict | None:
        """Monarch's knowledge-graph record for one ID: the codes it maps to, and linked terms (the
        MONDO diseases a gene causes, or the genes that cause a disease). None if Monarch lacks it."""
        data = await self._get(f"/entity/{quote(curie, safe=':')}")
        if not isinstance(data, dict) or not data.get("id"):
            return None
        ids = [
            *_as_list(data.get("xref")),
            *(m.get("id") for m in _as_list(data.get("mappings")) if isinstance(m, dict)),
        ]

        def linked(field: str, relation: str) -> list[dict]:
            return [
                {"relation": relation, "id": x["id"], "label": x.get("name") or "", "source": "monarch"}
                for x in _as_list(data.get(field))
                if isinstance(x, dict) and x.get("id")
            ]

        return {
            "id": data["id"],
            "label": data.get("name") or "",
            "xrefs": [i for i in dict.fromkeys(ids) if i and i != data["id"]],
            "related": linked("causes_disease", "causes") + linked("causal_gene", "caused by"),
        }

    # Semantic similarity over PHENIO (Monarch's merged ontology: HP, MP, uPheno, MONDO, GO, UBERON, CL, ...),
    # computed by semsimian on Monarch's servers. Works across species: an MP term against an HP term.
    SEMSIM_PREFIXES = frozenset({"HP", "MP", "ZP", "MONDO", "GO", "UBERON", "CL", "UPHENO"})

    async def semsim_compare(
        self, subjects: list[str], objects: list[str], metric: str = "jaccard_similarity"
    ) -> dict[str, dict]:
        """For each subject term, its best match among the objects: {subject: {match, score, subsumer, label}}."""
        if not subjects or not objects:
            return {}
        subs, objs = (",".join(quote(x, safe=":") for x in xs) for xs in (subjects, objects))
        data = await self._get(f"/semsim/compare/{subs}/{objs}", {"metric": metric})
        out = {}
        for sid, m in ((data or {}).get("subject_best_matches") or {}).items():
            out[sid] = {
                "match": m.get("match_target"),
                "label": m.get("match_target_label"),
                "score": round(float(m.get("score") or 0), 3),
                "subsumer": m.get("match_subsumer"),
                "subsumer_label": m.get("match_subsumer_label"),
            }
        return out

    PHENOTYPE_CATEGORY: ClassVar[dict[str, str]] = {
        "MONDO": "biolink:DiseaseToPhenotypicFeatureAssociation",
        "HGNC": "biolink:GeneToPhenotypicFeatureAssociation",
        "MGI": "biolink:GeneToPhenotypicFeatureAssociation",
    }

    async def phenotypes_of(self, curie: str, page: int = 500, max_rows: int = 5000) -> list[dict]:
        """The curated phenotypes of a disease (MONDO) or gene (HGNC, MGI): [{id, label}], every page of them.
        Negated associations ("does NOT have") are left out."""
        category = self.PHENOTYPE_CATEGORY.get(curie.split(":")[0])
        if not category:
            return []
        seen: dict[str, str] = {}
        offset = 0
        while offset < max_rows:
            data = await self._get(
                "/association", {"subject": curie, "category": category, "limit": page, "offset": offset}
            )
            items = (data or {}).get("items") or []
            for row in items:
                if isinstance(row, dict) and row.get("object") and not row.get("negated"):
                    seen.setdefault(row["object"], row.get("object_label") or "")
            offset += len(items)
            if not items or offset >= int((data or {}).get("total") or 0):
                break
        return [{"id": k, "label": v} for k, v in seen.items()]

    async def semsim_search(self, termset: list[str], group: str = "Human Diseases", limit: int = 50) -> list[dict]:
        """Which diseases (or genes of a species) best match a set of phenotypes: [{id, label, score}], best first.
        group: Human Diseases, Human Genes, Mouse Genes, Rat Genes, Zebrafish Genes, C. Elegans Genes."""
        if not termset:
            return []
        data = await self._request(
            "POST", f"{self.base}/semsim/search", json_body={"termset": termset, "group": group, "limit": limit}
        )
        return [
            {
                "id": (x.get("subject") or {}).get("id"),
                "label": (x.get("subject") or {}).get("name") or "",
                "score": round(float(x.get("score") or 0), 2),
            }
            for x in (data or [])
            if (x.get("subject") or {}).get("id")
        ]


class MyChemAdapter(Adapter):
    FIELDS = "chebi.id,chebi.name,pubchem.cid,drugbank.id"

    def _hits(self, data: Any, query: str) -> list[Candidate]:
        out: list[Candidate] = []
        seen: set[str] = set()
        qn = normalize(query)
        for i, h in enumerate((data or {}).get("hits", [])):
            chebis = [c for c in _as_list(h.get("chebi")) if isinstance(c, dict) and c.get("id")]
            if not chebis:
                continue
            # One compound can carry several ChEBI forms (neutral, zwitterion, ion): prefer the
            # one named like the query, then a neutral-looking name.
            best = max(
                chebis,
                key=lambda c: (
                    normalize(c.get("name", "")) == qn,
                    jaccard(c.get("name", ""), query),
                    not re.search(r"zwitterion|anion|cation|\(\d?[+-]\)", c.get("name", "")),
                ),
            )
            if best["id"] in seen:
                continue
            seen.add(best["id"])
            xrefs = [
                f"PUBCHEM.COMPOUND:{p['cid']}"
                for p in _as_list(h.get("pubchem"))
                if isinstance(p, dict) and p.get("cid")
            ]
            xrefs += [f"DRUGBANK:{d['id']}" for d in _as_list(h.get("drugbank")) if isinstance(d, dict) and d.get("id")]
            others = [c.get("name", "") for c in chebis if c is not best and c.get("name")]
            out.append(
                Candidate(
                    curie=best["id"],
                    label=best.get("name", ""),
                    ontology="chebi",
                    synonyms=others[:6],
                    xrefs=xrefs[:10],
                    score=1.0 / (1 + i),
                    source="mychem",
                )
            )
        return out

    async def search(self, query, kind, limit=5):
        # A quoted phrase: unquoted, "L-tyrosine" matches L-alanine first.
        data = await self._get("/query", {"q": f'"{query}"', "fields": self.FIELDS, "size": limit})
        return self._hits(data, query)

    async def by_identifier(self, ident: str) -> list[Candidate]:
        data = await self._get("/query", {"q": ident, "fields": self.FIELDS, "size": 1})
        return self._hits(data, ident)

    MESH_FIELDS = ("umls.mesh", "pharmgkb.xrefs.mesh", "drugcentral.xrefs.mesh_descriptor_ui")

    async def mesh_for_chebi(self, chebi: str) -> list[str]:
        """MeSH IDs for a ChEBI compound (ChEBI itself carries none): CHEBI:15365 -> ['D001241']."""
        data = await self._get("/query", {"q": f'chebi.id:"{chebi}"', "fields": ",".join(self.MESH_FIELDS), "size": 3})
        out: list[str] = []
        for h in (data or {}).get("hits", []):
            for path in self.MESH_FIELDS:
                v: Any = h
                for part in path.split("."):
                    v = v.get(part) if isinstance(v, dict) else None
                out += [str(x) for x in _as_list(v) if x]
        return list(dict.fromkeys(out))

    async def chebi_for_mesh(self, mesh: str, name: str = "") -> Candidate | None:
        """The ChEBI compound for a MeSH chemical ID (the reverse of mesh_for_chebi).

        MyChem files a compound under a UMLS concept (and so its MeSH code) by a loose name match: 'lipid
        kinase inhibitor' has the code of Lipids. And a curated source may give a derivative its parent's
        code: estradiol enanthate has that of estradiol. So a record counts when its ChEBI name is the name
        asked for or that of the concept with the code; or when a curated source has the code and the record
        is not filed under another one. None is better than another compound's ID."""
        curated = ("pharmgkb.xrefs.mesh", "drugcentral.xrefs.mesh_descriptor_ui", "ginas.xrefs.MESH")
        fields = dict.fromkeys((*self.MESH_FIELDS, *curated))
        data = await self._get(
            "/query",
            {
                "q": "(" + " OR ".join(f"{p}:{mesh}" for p in fields) + ") AND _exists_:chebi",
                "fields": ",".join((self.FIELDS, *fields, "umls.name")),
                "size": 20,
            },
        )

        def trust(hit: dict) -> tuple[bool, int]:
            umls = [u for u in _as_list(hit.get("umls")) if isinstance(u, dict)]
            ours = [u for u in umls if mesh in map(str, _as_list(u.get("mesh")))]
            names = {normalize(str(n)) for n in (name, *(n for u in ours for n in _as_list(u.get("name")))) if n}
            called = {normalize(c.get("name", "")) for c in _as_list(hit.get("chebi")) if isinstance(c, dict)}
            elsewhere = not ours and any(u.get("mesh") for u in umls)
            agree = sum(mesh in map(str, _as_list(_dig(hit, p))) for p in curated)
            return bool(called & names), 0 if elsewhere else agree

        hits = [h for h in (data or {}).get("hits", []) if any(trust(h))]
        found = self._hits({"hits": sorted(hits, key=trust, reverse=True)}, name)
        return found[0] if found else None


class ReactomeAdapter(Adapter):
    @staticmethod
    def _plain(s: Any) -> str:
        return _TAG.sub("", str(s or "")).strip()

    async def search(self, query, kind, limit=5):
        params = {"query": query, "types": "Pathway", "cluster": "true"}
        if self.spec.params.get("species"):
            params["species"] = self.spec.params["species"]
        data = await self._get("/search/query", params)
        out = []
        for group in (data or {}).get("results", []):
            for e in group.get("entries", []):
                if len(out) >= limit:
                    break
                st = e.get("stId") or e.get("id")
                if not st:
                    continue
                out.append(
                    Candidate(
                        curie=f"Reactome:{st}",
                        label=self._plain(e.get("name")),
                        ontology="reactome",
                        definition=self._plain(e.get("summation"))[:600],
                        score=1.0 / (1 + len(out)),
                        source="reactome",
                    )
                )
        return out

    async def get(self, curie):
        st = curie.split(":", 1)[-1]
        data = await self._get(f"/data/query/{st}")
        if not data or not data.get("stId"):
            return None
        summ = _as_list(data.get("summation"))
        text = summ[0].get("text", "") if summ and isinstance(summ[0], dict) else ""
        return TermDetail(
            curie=f"Reactome:{data['stId']}",
            label=data.get("displayName") or "",
            ontology="reactome",
            definition=self._plain(text)[:800],
            synonyms=[n for n in _as_list(data.get("name")) if n != data.get("displayName")],
            source="reactome",
            obsolete=False,
        )


class NCBITaxonomyAdapter(Adapter):
    def _auth(self) -> dict:
        return {"api_key": self.key} if self.key else {}

    async def _records(self, ids: list[str]) -> list[Candidate]:
        """Full taxonomy records: all common names ("bovine", "cow", ...) become synonyms."""
        if not ids:
            return []
        import xml.etree.ElementTree as ET

        xml = await self._request(
            "GET", f"{self.base}/efetch.fcgi", params={"db": "taxonomy", "id": ",".join(ids), **self._auth()}, text=True
        )
        try:
            root = ET.fromstring(xml or "<TaxaSet/>")
        except ET.ParseError as exc:
            raise SourceError(f"{self.spec.id}: unreadable answer") from exc
        out = []
        for i, t in enumerate(root.findall("./Taxon")):  # top level only; lineage has nested Taxon elements
            tid = t.findtext("TaxId")
            if not tid:
                continue
            names = t.find("OtherNames")
            syn = (
                []
                if names is None
                else [
                    e.text
                    for e in names
                    if e.tag in ("GenbankCommonName", "CommonName", "Synonym", "EquivalentName") and e.text
                ]
            )
            out.append(
                Candidate(
                    curie=f"NCBITaxon:{tid}",
                    label=t.findtext("ScientificName") or "",
                    ontology="ncbitaxon",
                    definition=", ".join(x for x in [t.findtext("Rank"), t.findtext("Division")] if x),
                    synonyms=list(dict.fromkeys(syn))[:12],
                    score=1.0 / (1 + i),
                    source="ncbi_taxonomy",
                )
            )
        return out

    async def search(self, query, kind, limit=5):
        data = await self._get(
            "/esearch.fcgi", {"db": "taxonomy", "term": query, "retmode": "json", "retmax": limit, **self._auth()}
        )
        ids = ((data or {}).get("esearchresult") or {}).get("idlist", [])
        return await self._records(ids[:limit])


class PubTatorAdapter(Adapter):
    """Literature normalisation. Gene hits are NCBI Gene IDs; disease and chemical hits are MeSH,
    which are bridged to MONDO / ChEBI so the result is always an ID the pipeline can verify."""

    def __init__(
        self, spec, timeout, genes: GeneClient, store: KnowledgeStore, bridge: Callable[[str], Adapter | None]
    ):
        super().__init__(spec, timeout)
        self.genes, self.store, self.bridge = genes, store, bridge

    async def search(self, query, kind, limit=5):
        concept = (self.spec.params.get("concepts") or {}).get(kind)
        if not concept:
            return []
        data = await self._get("/entity/autocomplete/", {"query": query, "concept": concept, "limit": limit})
        species = {s.strip().lower() for s in str(self.store.config.get("gene_species", "")).split(",") if s.strip()}

        async def one(i: int, h: dict) -> Candidate | None:
            db, ident = h.get("db"), str(h.get("db_id") or "")
            cand: Candidate | None = None
            if db == "ncbi_gene" and ident.isdigit():
                try:
                    cand = await self.genes.get(f"NCBIGene:{ident}")
                except httpx.HTTPError:
                    cand = None  # a hint, not an answer: skip it when MyGene is unreachable
                # Keep to the configured species: "(human)" / "(mouse)" in the label.
                if cand and species and not any(f"({s})" in cand.label for s in species):
                    cand = None
            elif db == "ncbi_mesh" and ident:
                if kind == "disease" and isinstance(md := self.bridge("mydisease"), MyDiseaseAdapter):
                    cand = await md.mondo_for_xref("mesh", ident)
                elif kind == "chemical" and isinstance(mc := self.bridge("mychem"), MyChemAdapter):
                    hits = await mc.by_identifier(ident)
                    cand = hits[0] if hits else None
                if cand:
                    cand.xrefs = list(dict.fromkeys([*cand.xrefs, f"MESH:{ident}"]))
            return cand.model_copy(update={"score": 1.0 / (1 + i), "source": "pubtator"}) if cand else None

        found = await asyncio.gather(*(one(i, h) for i, h in enumerate(data or [])), return_exceptions=True)
        out = [c for c in found if isinstance(c, Candidate)]
        # An ID that could not be bridged does not lose the others.
        if (failed := next((c for c in found if isinstance(c, BaseException)), None)) is not None:
            if not out:
                raise failed
            lost = [str(h.get("db_id")) for h, c in zip(data, found, strict=True) if isinstance(c, BaseException)]
            return Partial(out, SourceError(f"{self.spec.id}: no ID for {', '.join(lost)} ({failed})"))
        return out


class MyVariantAdapter(Adapter):
    """Variants: an rsID (or any MyVariant query) to the gene(s) it sits in and ClinVar conditions."""

    FIELDS = "dbsnp.rsid,dbsnp.gene.symbol,clinvar.rcv.conditions.name,clinvar.rcv.clinical_significance"

    async def search(self, query, kind, limit=5):
        q = query.strip()
        q = f"dbsnp.rsid:{q.lower()}" if re.fullmatch(r"(?i)rs\d+", q) else q
        data = await self._get("/query", {"q": q, "fields": self.FIELDS, "size": limit})
        out: list[Candidate] = []
        seen: set[str] = set()
        for i, h in enumerate((data or {}).get("hits", [])):
            snp = h.get("dbsnp") or {}
            rsid = snp.get("rsid")
            curie = f"dbSNP:{rsid}" if rsid else f"HGVS:{h.get('_id')}"
            genes = list(
                dict.fromkeys(
                    g.get("symbol") for g in _as_list(snp.get("gene")) if isinstance(g, dict) and g.get("symbol")
                )
            )
            conditions, significance = [], []
            for rcv in _as_list((h.get("clinvar") or {}).get("rcv")):
                if not isinstance(rcv, dict):
                    continue
                conditions += [
                    c.get("name") for c in _as_list(rcv.get("conditions")) if isinstance(c, dict) and c.get("name")
                ]
                if rcv.get("clinical_significance"):
                    significance.append(rcv["clinical_significance"])
            if curie in seen:
                continue
            seen.add(curie)
            desc = [f"variant {h.get('_id')}"]
            if genes:
                desc.append("in " + ", ".join(genes))
            if conditions:
                desc.append("ClinVar: " + "; ".join(dict.fromkeys(conditions[:5])))
            if significance:
                desc.append("(" + ", ".join(dict.fromkeys(significance[:3])) + ")")
            out.append(
                Candidate(
                    curie=curie,
                    label=f"{rsid or h.get('_id')}" + (f" ({', '.join(genes)})" if genes else ""),
                    ontology="dbsnp" if rsid else "hgvs",
                    definition=" ".join(desc)[:600],
                    synonyms=genes,
                    score=1.0 / (1 + i),
                    source="myvariant",
                )
            )
        return out


_RS = re.compile(r"(?:dbsnp:)?(rs\d+)", re.IGNORECASE)


def rs_number(curie: str | None) -> str | None:
    """'rs334' for 'dbSNP:rs334' (or 'rs334' itself); None for any other ID."""
    m = _RS.fullmatch((curie or "").strip())
    return m.group(1).lower() if m else None


class PubTatorLiterature:
    """What the literature connects: PubTator3 relations mined from PubMed.

    How PubTator3 behaves, which shapes this code:
    - Genes are keyed by symbol (@GENE_LEP), shared by every species' orthologue, and autocomplete
      shows one arbitrary species' Gene ID for it (LEP shows mouse 16846). So gene evidence is pooled
      across species.
    - /relations?e1=A&e2=B is order-independent: one call returns the rows in both directions.
      e2 may also be a type (gene, disease, chemical): all of A's neighbours of that type.
    - Direction is canonical by entity type, not meaning: gene-disease rows always run disease -> gene.
    - A variant is keyed by a name ('@VARIANT_p.F508del_CFTR_human') and carries its rs number in db_id
      ('rs113993960##'). Autocomplete also returns longer rs numbers that begin with the one asked for.
    - Some variant rows carry an older name of a relation ('association' beside 'associate'). They are one
      relation here, but the paper search knows each row's papers only under the name the row has.
    """

    OLDER_NAMES: ClassVar[dict[str, str]] = {
        "association": "associate",
        "positive_correlation": "positive_correlate",
        "negative_correlation": "negative_correlate",
    }

    CONCEPTS: ClassVar[dict[str, str]] = {
        "gene": "GENE",
        "disease": "DISEASE",
        "chemical": "CHEMICAL",
        "phenotype": "DISEASE",
        "variant": "VARIANT",
    }
    PREFIX_KIND: ClassVar[dict[str, str]] = {
        "@GENE_": "gene",
        "@DISEASE_": "disease",
        "@CHEMICAL_": "chemical",
        "@VARIANT_": "variant",
    }

    def __init__(self, adapter: Adapter, bridge: Callable[[str], Adapter | None] | None = None):
        self.a = adapter
        self.bridge = bridge or (lambda _source_id: None)

    async def _autocomplete(self, query: str, concept: str, limit: int) -> list[dict]:
        return list(
            await self.a._get("/entity/autocomplete/", {"query": query, "concept": concept, "limit": limit}) or []
        )

    async def _mesh_codes(self, term: dict) -> set[str]:
        mesh = set((term.get("codes") or {}).get("MeSH") or [])
        curie = str(term.get("curie") or "")
        if not mesh and curie.upper().startswith("CHEBI:") and isinstance(mc := self.bridge("mychem"), MyChemAdapter):
            mesh |= set(await mc.mesh_for_chebi(curie))  # a failure is said by the caller: not "no entry"
        return mesh

    async def entity_id(self, term: dict) -> dict | None:
        """Our grounded term -> PubTator's entity id (e.g. NCBIGene:4780 -> @GENE_NFE2L2)."""
        concept = self.CONCEPTS.get(term.get("kind") or "")
        label = term.get("label") or ""
        if not concept or not label:
            return None
        curie = str(term.get("curie") or "")
        if concept == "VARIANT":  # by rs number only: a name like F508del exists in many genes
            rs = rs_number(curie)
            for h in await self._autocomplete(rs, concept, 10) if rs else []:
                if str(h.get("db_id") or "").split("#")[0].lower() == rs:
                    return {"pubtator_id": h["_id"], "name": rs, "matched_by": "rs number"}
            return None
        if term.get("ontology") == "ncbigene" or curie.startswith("NCBIGene:"):
            gene_id = curie.split(":", 1)[-1]
            symbol = label.split(" (")[0].split(":")[0].strip()
            hits = await self._autocomplete(symbol, "GENE", 20)
            for h in hits:
                if str(h.get("db_id") or "") == gene_id:
                    return {"pubtator_id": h["_id"], "name": h.get("name", ""), "matched_by": "gene ID"}
            for h in hits:  # the symbol entity, shown with another species' Gene ID (LEP -> mouse 16846)
                if h.get("db") == "ncbi_gene" and str(h.get("name", "")).lower() == symbol.lower():
                    return {"pubtator_id": h["_id"], "name": h.get("name", ""), "matched_by": "symbol"}
            return None
        mesh = await self._mesh_codes(term)
        # The label, the label without a stereo prefix such as "(E)-", then the shortest synonyms
        # (the first ones alphabetically are often long IUPAC names).
        synonyms = sorted({s for s in term.get("synonyms") or [] if s}, key=len)[:6]
        queries = [label, re.sub(r"^\([^)]{1,12}\)-", "", label), *synonyms]
        by_name: dict | None = None
        for query in dict.fromkeys(q for q in queries if q):
            hits = await self._autocomplete(query, concept, 5)
            for h in hits:
                if mesh and str(h.get("db_id") or "") in mesh:
                    return {"pubtator_id": h["_id"], "name": h.get("name", ""), "matched_by": "MeSH"}
            if by_name is None:  # no shared ID to check: only the same name (or synonym) as asked
                exact = next((h for h in hits if f"<m>{query.lower()}</m>" in str(h.get("match", "")).lower()), None)
                close = next(
                    (h for h in hits if jaccard(h.get("name", ""), query) >= 0.75), None
                )  # same words, reordered
                if exact or close:
                    h = exact or close
                    by_name = {"pubtator_id": h["_id"], "name": h.get("name", ""), "matched_by": "name"}
                    if not mesh:
                        return by_name
        return by_name  # it had a MeSH code that no hit carried: the name match, flagged as such

    async def resolve(self, pubtator_id: str) -> dict:
        """PubTator's entity id -> its kind and source ID (NCBI Gene / MeSH), for mapping back to ontologies."""
        kind = next((k for p, k in self.PREFIX_KIND.items() if pubtator_id.startswith(p)), "")
        name = pubtator_id.split("_", 1)[-1].replace("_", " ")
        out = {"pubtator_id": pubtator_id, "kind": kind, "name": name}
        concept = {"gene": "GENE", "disease": "DISEASE", "chemical": "CHEMICAL"}.get(kind)
        if concept:
            for h in await self._autocomplete(name, concept, 10):
                if h.get("_id") == pubtator_id:
                    out.update(name=h.get("name") or name, db=h.get("db"), db_id=str(h.get("db_id") or ""))
                    break
        return out

    async def relations(self, e1: str, e2: str, rel_type: str | None = None) -> list[dict]:
        """The rows between two entities (or one and a type). `type` is the relation's current name, and
        `listed_as` the name this row has at PubTator, which papers() must be asked with."""
        older = rel_type in self.OLDER_NAMES.values() and e1.startswith("@VARIANT_")
        params = {"e1": e1, "e2": e2, **({"type": rel_type} if rel_type and not older else {})}
        rows = []
        for r in await self.a._get("/relations", params) or []:
            name = r.get("type") or "associate"
            rows.append({**r, "type": self.OLDER_NAMES.get(name, name), "listed_as": name})
        return [r for r in rows if r["type"] == rel_type] if older else rows

    async def papers(self, e1: str, e2: str, rel_type: str = "ANY", n: int = 3) -> dict:
        data = await self.a._get("/search/", {"text": f"relations:{rel_type}|{e1}|{e2}"}) or {}
        return {
            "count": data.get("count"),
            "top": [
                {
                    "pmid": r.get("pmid"),
                    "title": r.get("title"),
                    "journal": r.get("journal"),
                    "year": str(r.get("date") or "")[:4],
                }
                for r in (data.get("results") or [])[:n]
            ],
        }


NL, TAB = chr(10), chr(9)


class StillQueued(SourceError):
    """A job is out and did not come back in the time given: asking again later may find it."""


class PubTatorTextAdapter(Adapter):
    """PubTator's own taggers (GNorm2, tmVar3, NLM-Chem, ...) run over a free text.

    The service is a queue and has no quicker door for a text of your own: a short text has taken 50 to
    150 seconds, however often it is asked. So a text is sent once. Callers of the same text share the job,
    a caller that stops waiting does not stop it, and what came back is kept (keep_days) so the text is not
    queued again. A job an earlier run sent is asked for before a new one is sent: the service keeps a
    finished result and gives it again. annotate() waits for the job, so call it through
    SourceRegistry.start_scan / scan_result or an analysis, which run it in the background.

    The wait is per job, not per text, so many texts go in one job (annotate_many): each as a document with
    an id of its own, as NCBI advises. What comes back is filed text by text, exactly as a single scan files
    it, so a later scan or analysis of any of those texts finds its result."""

    RESUME = 3600.0  # a job sent this long ago or less is asked for again before a new one is sent
    MOST = 2000  # texts remembered
    BATCH = 100_000  # characters in one job of many texts (NCBI suggests 100,000 to 200,000)
    # What ends a line, and a tab: a text goes into a job of many as one line of a PubTator document.
    _BREAKS = re.compile("[\t\n\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")

    can_annotate = True
    slow = True
    TYPES: ClassVar[dict[str, str]] = {
        "Gene": "NCBIGene",
        "Species": "NCBITaxon",
        "Disease": "MESH",
        "Chemical": "MESH",
        "SNP": "dbSNP",
        "DNAMutation": "HGVS",
        "ProteinMutation": "HGVS",
        "CellLine": "Cellosaurus",
    }

    def __init__(
        self,
        spec,
        timeout,
        genes: GeneClient,
        bridge: Callable[[str], Adapter | None],
        kept: Path | None = None,
    ):
        super().__init__(spec, timeout)
        self.genes, self.bridge = genes, bridge
        self.kept = kept  # a small file: the jobs sent and the rows that came back, by a hash of the text
        self._memory: dict[str, dict] = {}  # the same, for this process (all there is when no file can be kept)
        self._jobs: dict[str, asyncio.Task] = {}
        self._sending: dict[str, asyncio.Future] = {}  # texts being sent right now, by the call sending them
        self._written = True  # False after a write that failed: then the memory counts too
        self._unread = False  # True when the file was there and could not be read
        self._stamp: tuple | None = None  # the file as it was when last read, so it is read again only when changed
        self._loaded: Any = {}

    async def aclose(self) -> None:
        for task in self._jobs.values():
            if not task.done():
                with contextlib.suppress(RuntimeError):  # its loop is gone already
                    task.cancel()
        self._jobs.clear()
        await super().aclose()

    async def _raw_post(self, path: str, data: dict) -> httpx.Response:
        async with self._lock:
            wait = self._last + self._interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()
        start = time.perf_counter()
        line = {"source": self.spec.id, "asked": record.asked(path, data), "answer_from": "the source"}
        try:
            r = await self._client.post(f"{self.base}{path}", data=data)
        except httpx.HTTPError as exc:
            record.write("lookup", **line, answered=False, error=type(exc).__name__, seconds=record.since(start))
            raise
        # The queue answers 400 or 404 while a job is not ready.
        ready = {} if r.status_code == 200 else {"error": f"status {r.status_code}"}
        record.write("lookup", **line, answered=r.status_code == 200, **ready, seconds=record.since(start))
        return r

    # ---- what is remembered between calls and between runs
    def _number(self, name: str, default: float) -> float:
        try:
            return float(self.spec.params.get(name, default))
        except TypeError, ValueError:
            return default

    def _lasts(self, entry: dict) -> float:
        """Seconds an entry counts for: a result for keep_days (one that found nothing for a day at most, as
        the taggers are not always all running), a job that was sent for RESUME."""
        if "rows" not in entry:
            return self.RESUME
        keep = self._number("keep_days", 7) * 86400
        return keep if entry["rows"] else min(keep, 86400.0)

    def _usable(self, entry, now: float) -> bool:
        if not isinstance(entry, dict):
            return False
        at = entry.get("at")
        if isinstance(at, bool) or not isinstance(at, int | float):
            return False
        whole = isinstance(entry["rows"], str) if "rows" in entry else bool(entry.get("session"))
        whole = whole and isinstance(entry.get("session", ""), str)
        # A time in the future (a clock that was wrong, an edited file) would never run out: not counted.
        return whole and -60 <= now - at < self._lasts(entry)

    def _load(self, kept: Path) -> Any:
        """What the file holds. It is read and parsed again only when it has changed: a scan of many texts
        looks at it once or twice for each text."""
        try:
            st = kept.stat()
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            if stamp != self._stamp:
                self._loaded = json.loads(kept.read_text(encoding="utf-8"))
                self._stamp = stamp
            return self._loaded
        except FileNotFoundError, ValueError:  # removed, or not what was written: nothing is remembered
            self._stamp = None
            return {}
        except OSError:  # there, and could not be read just now (another process has it): not lost
            self._stamp, self._unread = None, True
            return {}

    def _remembered(self) -> dict[str, dict]:
        """What still counts. The file is what is believed: remove it and every text is asked anew, in a
        running server too. This process's own memory counts only when there is no file to write."""
        now = time.time()
        jobs: dict[str, dict] = {}
        self._unread = False
        if self.kept is not None:
            loaded = self._load(self.kept)
            if isinstance(loaded, dict):
                jobs = {k: v for k, v in loaded.items() if self._usable(v, now)}
        if self.kept is None or not self._written or self._unread:
            for key, entry in self._memory.items():
                if self._usable(entry, now) and (key not in jobs or entry["at"] >= jobs[key]["at"]):
                    jobs[key] = entry
        return jobs

    def _remember(self, key: str, entry: dict) -> None:
        self._remember_all({key: entry})

    def _remember_all(self, entries: dict[str, dict], drop: Collection[str] = ()) -> None:
        jobs = self._remembered() | entries
        for key in drop:
            jobs.pop(key, None)
        jobs = dict(sorted(jobs.items(), key=lambda kv: kv[1]["at"]))
        if len(jobs) > self.MOST:
            # Results go first, the oldest first. A job that is out is the last to be forgotten: forgetting
            # it would send its text again.
            order = [k for k, v in jobs.items() if "rows" in v] + [k for k, v in jobs.items() if "rows" not in v]
            for key in order[: len(jobs) - self.MOST]:
                del jobs[key]
        self._memory = jobs
        if self.kept is None:
            return
        if self._unread:  # never written from less than the file holds: the memory counts until a write works
            self._written = False
            return
        try:
            _atomic_write(self.kept, json.dumps(jobs, indent=1) + "\n")
            self._written = True
        except OSError:  # a folder that cannot be written: remembered in this process only
            self._written = False

    # ---- the job
    def _concept(self) -> str:
        return str(self.spec.params.get("bioconcept", "All"))

    def _key(self, text: str, concept: str) -> str:
        # A text with line ends is sent on one line (see _BREAKS). What was kept for it before that has
        # positions that do not fit, so it has another key and is read anew.
        mark = "|on one line" if self._BREAKS.search(text) else ""
        return hashlib.sha256(f"{self.base}|{concept}|{text}{mark}".encode()).hexdigest()[:32]

    # ---- one sender at a time for a text
    async def _others_sending(self, keys: Collection[str]) -> bool:
        """Wait while another call is sending any of these texts, so that what it sent is found and not sent
        twice. True if there was something to wait for."""
        loop = asyncio.get_running_loop()
        waited = False
        while held := {
            f for k in keys if (f := self._sending.get(k)) is not None and not f.done() and f.get_loop() is loop
        }:
            waited = True
            await asyncio.wait(held)
        return waited

    @contextlib.contextmanager
    def _reserved(self, keys: Collection[str]):
        """These texts are being sent by this call. Entered with nothing awaited since _others_sending."""
        mine = asyncio.get_running_loop().create_future()
        self._sending |= dict.fromkeys(keys, mine)
        try:
            yield
        finally:
            if not mine.done():
                mine.set_result(None)
            self._sending = {k: f for k, f in self._sending.items() if f is not mine}

    async def _send_alone(self, text: str, concept: str, key: str) -> str | None:
        """Send one text as a job of its own. None when another call was sending it meanwhile: then what is
        remembered is looked at again."""
        if await self._others_sending([key]):
            return None
        with self._reserved([key]):
            return await self._submit(self._BREAKS.sub(" ", text), concept, key)

    async def annotate(self, text):
        return await self._parse(await self._found(text))

    async def annotate_kept(self, text: str) -> list[Hint] | None:
        """What an earlier scan of this text found, if that is kept. None when the text has not been scanned,
        or its job has not come back: nothing is queued and nothing is waited for."""
        text = text[:20000]
        known = self._remembered().get(self._key(text, self._concept())) or {}
        return await self._parse(known["rows"]) if "rows" in known else None

    async def _found(self, text: str) -> str:
        """The rows for one text, from the one job all its callers share."""
        text = text[:20000]
        concept = self._concept()
        key = self._key(text, concept)
        return await self._shared(key, lambda: self._job(text, concept, key))

    async def _shared(self, name: str, make: Callable[[], Any]) -> Any:
        """Await the job of this name, starting it if it is not running. A caller that stops waiting does not
        stop it."""
        task = self._jobs.get(name)
        if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
            task = asyncio.get_running_loop().create_task(make())
            # Nobody may be waiting when it ends: read the outcome so a late failure is not logged as lost.
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            self._jobs = {k: t for k, t in self._jobs.items() if not t.done()} | {name: task}
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            me = asyncio.current_task()
            if task.cancelled() and not (me is not None and me.cancelling()):
                # The job was stopped and this caller was not: the source's settings changed under it.
                raise SourceError(
                    f"{self.spec.id}: the scan was stopped (the source's settings changed, or the server is "
                    "closing); scan the text again to ask for its job"
                ) from None
            raise

    # ---- many texts in one job
    async def annotate_many(self, texts: list[str], wait_seconds: float = 30) -> dict:
        """Queue the texts that are not known yet in as few jobs as possible, wait up to wait_seconds for the
        answers, and file each text's rows as a single scan files them. Says, text by text, how many terms
        were found, or that its job is still out, or why it was not sent.

        Sending is done to its end whatever the wait: a caller that leaves in the middle (the command line)
        would leave a job the service took and this side did not remember. What was refused is known then,
        and is said at once."""
        concept = self._concept()
        cut = [t[:20000] for t in texts]
        keys = [self._key(t, concept) if t.strip() else "" for t in cut]
        wanted = {k: t for k, t in zip(keys, cut, strict=True) if k}
        name = "many:" + hashlib.sha256("".join(sorted(wanted)).encode()).hexdigest()[:32]
        sent = await self._shared(name, lambda: self._send_many(wanted, concept)) if wanted else {}
        found: dict[str, int | tuple[str, str]] = dict(sent.get("failed", {}))
        asked = {k: asyncio.ensure_future(self._found(t)) for k, t in wanted.items() if k not in found}
        try:
            if asked:
                await asyncio.wait(asked.values(), timeout=wait_seconds)
            back = {key for key, answer in asked.items() if answer.done()}
        finally:
            for answer in asked.values():  # this caller stops waiting; the jobs go on
                answer.cancel()
        for key, answer in asked.items():
            if key not in back or answer.cancelled():
                found[key] = ("waiting", "its job has not come back yet")
            elif isinstance(exc := answer.exception(), StillQueued):
                found[key] = ("waiting", str(exc))
            elif exc is not None:
                found[key] = ("failed", str(exc) if isinstance(exc, SourceError) else type(exc).__name__)
            else:
                found[key] = len(answer.result().splitlines())
        results = []
        for i, key in enumerate(keys):
            if not key:
                results.append({"index": i, "status": "empty text"})
            elif isinstance(one := found[key], int):
                results.append({"index": i, "status": "done", "terms": one})
            else:
                results.append({"index": i, "status": one[0], "why": one[1]})
        counts = {k: sent.get(k, 0) for k in ("kept_already", "queued_already", "sent", "jobs")}
        return {"texts": len(texts), "different_texts": len(wanted), **counts, "results": results}

    async def _send_many(self, wanted: dict[str, str], concept: str) -> dict:
        """Send what is not known yet, in as few jobs as possible. Says what could not be sent, and counts."""
        await self._others_sending(wanted)
        # From here to the reservation nothing is awaited: what is not known now is this call's to send.
        known = self._remembered()
        limit, now = self._number("max_wait_seconds", 240), time.time()

        def lost(key: str) -> bool:
            """Queued on its own, has had its time, and nothing here is asking for it. Asked for again on its
            own it would be sent again on its own."""
            entry, task = known[key], self._jobs.get(key)
            alone = "rows" not in entry and "doc" not in entry
            return alone and now - entry["at"] > limit and (task is None or task.done())

        new = [(k, t) for k, t in wanted.items() if k not in known]
        old = [(k, t) for k, t in wanted.items() if k in known and lost(k)]
        failed: dict[str, tuple[str, str]] = {}
        sent = jobs = 0
        with self._reserved([k for k, _ in new + old]):
            # A job sent long ago may have finished since: each is asked for once. What it gives is kept, and
            # only a text whose job is still not ready goes out again, in the job of many.
            ready = await asyncio.gather(*(self._ask_once(known[k]["session"]) for k, _ in old))
            got = {
                k: {"rows": rows, "at": time.time()}
                for (k, _), rows in zip(old, ready, strict=True)
                if rows is not None
            }
            if got:
                self._remember_all(got)
            new += [(k, t) for k, t in old if k not in got]
            most = max(1000.0, self._number("batch_characters", self.BATCH))
            packs: list[list[tuple[str, str]]] = []
            size = 0.0
            for k, t in new:
                if not packs or size + len(t) > most:
                    packs.append([])
                    size = 0.0
                packs[-1].append((k, t))
                size += len(t)
            for pack in packs:
                # Each text is one document: its id, the text as the title line, and an empty abstract.
                body = "".join(
                    f"{i}|t|{self._BREAKS.sub(' ', t)}{NL}{i}|a|-{NL}{NL}" for i, (_, t) in enumerate(pack, 1)
                )
                try:
                    await self._submit(body, concept, "", members=[k for k, _ in pack])
                    sent, jobs = sent + len(pack), jobs + 1
                except SourceError as exc:
                    # Not sent one by one instead: that would put every text of the job in the queue on its own.
                    failed |= {k: ("failed", f"not sent: {exc}") for k, _ in pack}
        fresh = {k for k, _ in new}
        return {
            "failed": failed,
            "kept_already": sum("rows" in known[k] for k in wanted if k in known),
            "queued_already": sum("rows" not in known[k] for k in wanted if k in known and k not in fresh),
            "sent": sent,
            "jobs": jobs,
        }

    async def _ask_once(self, session: str) -> str | None:
        """The rows of a job sent on its own earlier, if it is finished; None if it is not (or is not known)."""
        try:
            res = await self._raw_post("/retrieve.cgi", {"id": session})
        except httpx.HTTPError:
            return None
        if res.status_code == 200:
            rows = self._rows(res.text)
            if rows or "|t|" in res.text:
                return NL.join(rows)
        return None

    async def _collect_many(self, session: str, at: float) -> dict:
        """Wait for a job of many texts, file each text's rows under that text's own key, and give what the
        answer held: the documents it read and the rows of each."""
        poll, limit = self._number("poll_seconds", 5), self._number("max_wait_seconds", 240)
        deadline = time.monotonic() + limit
        last: int | str | None = None
        empty, first = 0, True
        while time.monotonic() < deadline:
            if not first:
                await asyncio.sleep(poll)
            first = False  # asked at once: a job sent by an earlier call may be ready
            try:
                res = await self._raw_post("/retrieve.cgi", {"id": session})
            except httpx.HTTPError as exc:  # one lost poll is not a lost job
                last = type(exc).__name__
                continue
            last = res.status_code
            if res.status_code in (401, 403):
                raise SourceError(f"{self.spec.id}: retrieve refused ({res.status_code})")
            age = time.time() - at
            if res.status_code in (400, 404) and age > 4 * limit:
                # It has had its time several times over and is still "not ready": the service no longer
                # knows it (it answers an unknown id the same way). Its texts are forgotten, so they are sent
                # again when next asked for. Said at the first such answer, as for a text sent alone: a
                # caller that waits only briefly (the command line) must get this far too.
                gone = [k for k, e in self._remembered().items() if e.get("session") == session and "rows" not in e]
                self._remember_all({}, drop=gone)
                raise SourceError(
                    f"{self.spec.id}: the job sent {age / 60:.0f} minutes ago is not known to the service any "
                    f"more (last answer {last}); its texts are sent again when they are next asked for"
                )
            empty = empty + 1 if res.status_code == 200 and not res.text.strip() else 0
            if res.status_code == 200:
                answer = self._read_many(res.text)
                # Tagged, or read and nothing found, or empty for good (a job for one type of concept that
                # found nothing answers 200 with no body).
                if answer["read"] or answer["rows"] or empty >= 3:
                    self._file_many(session, answer)
                    return answer
        raise StillQueued(
            f"{self.spec.id}: no result after {limit:.0f}s (last answer {last}); the job is remembered, so "
            "the same texts ask for it again before anything new is queued"
        )

    @staticmethod
    def _read_many(body: str) -> dict:
        """An answer by document: the ids it read (those it repeats the text of) and each one's rows. With no
        text repeated at all there is no telling which were read: then all count as read."""
        lines = body.splitlines()
        titles = {line.split("|t|", 1)[0] for line in lines if "|t|" in line}
        rows: dict[str, list[str]] = {}
        for line in lines:
            cols = line.split(TAB)
            if len(cols) >= 6 and cols[1].isdigit() and cols[2].isdigit() and "|" not in cols[0]:
                rows.setdefault(cols[0], []).append(line)
        return {"read": titles, "rows": {doc: NL.join(found) for doc, found in rows.items()}, "all": not titles}

    def _file_many(self, session: str, answer: dict) -> None:
        """Each document's rows to its text. A document the answer does not hold stays as it was."""
        now = time.time()
        filed = {}
        for key, entry in self._remembered().items():
            doc = entry.get("doc")
            mine = entry.get("session") == session and "rows" not in entry and isinstance(doc, str)
            if mine and (answer["all"] or doc in answer["read"]):
                filed[key] = {"rows": answer["rows"].get(doc, ""), "at": now}  # the rows, not the text
        if filed:
            self._remember_all(filed)

    async def _submit(self, text: str, concept: str, key: str, members: list[str] | None = None) -> str:
        """Send the text; the answer is the job's id. Sent a second time only after no connection, or a 502
        or 503 (the service says those of itself for a moment, before it takes a text). After anything else
        the text may have been taken, and sending it again could queue it twice."""
        pause = min(self._number("poll_seconds", 5), 2.0)
        problem = "no answer"
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(pause)
            try:
                r = await self._raw_post("/request.cgi", {"text": text, "bioconcept": concept})
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                problem = f"submit failed ({type(exc).__name__})"
                continue
            except httpx.HTTPError as exc:  # it may have arrived
                raise SourceError(f"{self.spec.id}: submit failed ({type(exc).__name__})") from exc
            if r.status_code in (502, 503):
                problem = f"submit failed ({r.status_code})"
                continue
            if r.status_code != 200:
                raise SourceError(f"{self.spec.id}: submit failed ({r.status_code})")
            try:
                session = str(r.json()["id"])
            except (ValueError, KeyError, TypeError) as exc:
                raise SourceError(f"{self.spec.id}: unexpected submit answer") from exc
            at = time.time()
            if members is None:
                self._remember(key, {"session": session, "at": at})
            else:  # a job of many texts: each text knows the job and which of its documents it is
                self._remember_all({k: {"session": session, "at": at, "doc": str(i)} for i, k in enumerate(members, 1)})
            return session
        raise SourceError(f"{self.spec.id}: {problem}")

    @staticmethod
    def _rows(body: str) -> list[str]:
        """The annotation rows of an answer: document id, start, end, words, type, identifier. The line that
        repeats the text is not one, whatever it holds."""
        ids = {line.split("|t|", 1)[0] for line in body.splitlines() if "|t|" in line}
        rows = []
        for line in body.splitlines():
            cols = line.split("\t")
            a_row = len(cols) >= 6 and cols[1].isdigit() and cols[2].isdigit() and "|" not in cols[0]
            if a_row and (not ids or cols[0] in ids):
                rows.append(line)
        return rows

    async def _job(self, text: str, concept: str, key: str) -> str:
        """The rows PubTator found in the text: from what is remembered, from a job already sent, or from a
        new one."""
        poll, limit = self._number("poll_seconds", 5), self._number("max_wait_seconds", 240)
        await self._others_sending([key])  # in a job of many that is going out now: found there, not sent again
        known = self._remembered().get(key) or {}
        if "rows" in known:
            return known["rows"]
        session = known.get("session")
        doc = known.get("doc")
        if session is not None and isinstance(doc, str):
            # It went out in a job of many texts: that job is waited for once, by all of them.
            out, at = session, known["at"]
            answer = await self._shared(f"job:{out}", lambda: self._collect_many(out, at))
            if answer["all"] or doc in answer["read"]:
                rows = answer["rows"].get(doc, "")
                if "rows" not in (self._remembered().get(key) or {}):  # not filed with the others: kept here
                    self._remember(key, {"rows": rows, "at": time.time()})
                return rows
            session = None  # the answer was read and did not hold this text: it is sent on its own
        resumed = session is not None
        age = time.time() - known["at"] if resumed else 0.0
        if session is None:
            session = await self._send_alone(text, concept, key)
            if session is None:
                return await self._job(text, concept, key)
        deadline = time.monotonic() + limit
        last: int | str | None = None
        empty = 0
        while time.monotonic() < deadline:
            if not resumed:  # a job sent earlier may be ready now: ask at once
                await asyncio.sleep(poll)
            try:
                res = await self._raw_post("/retrieve.cgi", {"id": session})
            except httpx.HTTPError as exc:  # one lost poll is not a lost job
                last = type(exc).__name__
                if resumed:  # still to be asked for the first time: not at once again
                    await asyncio.sleep(poll)
                continue
            last = res.status_code
            if res.status_code == 200:
                rows = self._rows(res.text)
                if rows or "|t|" in res.text:  # tagged, or read and nothing found
                    found = "\n".join(rows)
                    self._remember(key, {"rows": found, "at": time.time()})  # the rows, not the text
                    return found
            if res.status_code in (401, 403):
                raise SourceError(f"{self.spec.id}: retrieve refused ({res.status_code})")
            # Anything else means "not ready yet": the service has answered that with 404, and with a
            # 400 HTML page, while the job is still queued. Keep waiting until the deadline.
            empty = empty + 1 if res.status_code == 200 and not res.text.strip() else 0
            if empty >= 3:  # a job for one type of concept that found nothing answers 200 with no body, for good
                self._remember(key, {"rows": "", "at": time.time()})
                return ""
            if resumed:
                resumed = False
                if age > limit:
                    # It has had its time and is still "not ready": the service no longer knows it (it answers
                    # an unknown id the same way). Send the text again.
                    again = await self._send_alone(text, concept, key)
                    if again is None:
                        return await self._job(text, concept, key)
                    session = again
        raise StillQueued(
            f"{self.spec.id}: no result after {limit:.0f}s (last answer {last}); the job is remembered, so "
            "the same text asks for it once more before queueing a new one"
        )

    async def _parse(self, body: str) -> list[Hint]:
        rows = []
        for line in body.splitlines():
            cols = line.split("\t")
            if len(cols) < 6:
                continue
            _, start, end, span, typ, ident = cols[:6]
            prefix = self.TYPES.get(typ, typ)
            for one in [i for i in re.split(r"[;,]", ident) if i] or [""]:
                one = one.split(":", 1)[-1] if one.upper().startswith(("MESH:", "TAXID:")) else one
                rows.append((start, end, span, typ, prefix, one))

        unbridged: list[SourceError] = []

        async def hint(start: str, end: str, span: str, typ: str, prefix: str, one: str) -> Hint:
            curie = f"{prefix}:{one}" if one else f"{prefix}:?"
            label, note = "", ""
            if prefix == "NCBIGene" and one.isdigit():
                try:
                    g = await self.genes.get(curie)
                except httpx.HTTPError:
                    g = None
                label = g.label if g else ""
            elif prefix == "MESH" and typ == "Disease" and isinstance(md := self.bridge("mydisease"), MyDiseaseAdapter):
                try:
                    c = await md.mondo_for_xref("mesh", one)
                except SourceError as exc:
                    c = None  # the term was found all the same: it keeps its MeSH ID
                    unbridged.append(exc)
                if c:
                    note, curie, label = f"MeSH {one}", c.curie, c.label
            return Hint(
                text=span,
                curie=curie,
                label=label or note,
                source=self.spec.id,
                start=int(start) if start.isdigit() else None,
                end=int(end) if end.isdigit() else None,
            )

        hints = list(await asyncio.gather(*(hint(*r) for r in rows)))
        if unbridged:
            return Partial(hints, unbridged[0], "diseases it found may have only their MeSH ID in this answer")
        return hints


class BioPortalAdapter(Adapter):
    can_annotate = True

    def _headers(self) -> dict:
        return {"Authorization": f"apikey token={self.key}"}

    def _ontologies(self) -> str:
        return ",".join(self.spec.params.get("ontologies") or [])

    async def search(self, query, kind, limit=5):
        params = {"q": query, "pagesize": limit, "include": "prefLabel,synonym,definition"}
        if self._ontologies():
            params["ontologies"] = self._ontologies()
        data = await self._get("/search", params, headers=self._headers())
        out = []
        for i, c in enumerate((data or {}).get("collection", [])):
            curie = iri_to_curie(c.get("@id", ""))
            if not curie:
                continue
            out.append(
                Candidate(
                    curie=curie,
                    label=c.get("prefLabel") or "",
                    ontology=curie_prefix(curie).lower(),
                    definition=" ".join(_as_list(c.get("definition")))[:600],
                    synonyms=_as_list(c.get("synonym"))[:12],
                    score=1.0 / (1 + i),
                    source="bioportal",
                )
            )
        return out

    async def annotate(self, text):
        data = {"text": text[:20000], "longest_only": "true", "include": "prefLabel"}
        if self._ontologies():
            data["ontologies"] = self._ontologies()
        res = await self._request("POST", f"{self.base}/annotator", data=data, headers=self._headers())
        hints: list[Hint] = []
        for a in res or []:
            cls = a.get("annotatedClass") or {}
            curie = iri_to_curie(cls.get("@id", ""))
            if not curie:
                continue
            for span in a.get("annotations") or [{}]:
                hints.append(
                    Hint(
                        text=span.get("text", "").strip() or cls.get("prefLabel", ""),
                        curie=curie,
                        label=cls.get("prefLabel") or "",
                        source="bioportal",
                        start=span.get("from"),
                        end=span.get("to"),
                    )
                )
        return hints


class CellosaurusAdapter(Adapter):
    """Named cell lines (A549, HepG2, HeLa) from Cellosaurus, the SIB knowledge resource on cell lines.

    Only a line whose name or synonym is the query is returned, never a look-alike: a search for 'A549' also
    matches hundreds of engineered sublines. What the line was derived from (species, tissue, the donor's
    disease) comes back as `related`, so it is reported as the line's origin and not as a finding of the text.
    A site the line was taken from keeps the record's `site_type`: 'Metastatic' means a metastasis found there."""

    _TAIL = re.compile(r"\s+(?:cell\s+lines?|cells?|lines?)$", re.IGNORECASE)
    _ACCESSION = re.compile(r"CVCL_[A-Z0-9]{4,}")

    @staticmethod
    def _compact(name: str) -> str:
        return re.sub(r"[^0-9a-z]+", "", fold(name))  # 'Hep-G2', 'Hep G2' and 'HepG2' are one name

    @staticmethod
    def _names(cl: dict) -> tuple[str, list[str]]:
        names = [n for n in _as_list(cl.get("name-list")) if isinstance(n, dict) and n.get("value")]
        label = next((n["value"] for n in names if n.get("type") == "identifier"), "")
        return label, [n["value"] for n in names if n["value"] != label]

    @staticmethod
    def _sites(cl: dict) -> list[tuple[str, str, list]]:
        """Where the line was taken from: the site as the record words it ('Fetal brain'), its type ('In situ',
        or 'Metastatic' for a line grown from a metastasis found there) and the anatomy terms given for it."""
        out = []
        for entry in _as_list(cl.get("derived-from-site-list")):
            site = entry.get("site") if isinstance(entry, dict) else None
            if isinstance(site, dict):
                xrefs = [x for x in _as_list(site.get("xref-list")) if isinstance(x, dict)]
                out.append((str(site.get("value") or "").strip(), str(site.get("site-type") or "").strip(), xrefs))
        return out

    @staticmethod
    def _from(cl: dict) -> str:
        """The sites in words. A metastatic site is said to be one: BeWo is a placental line grown from a
        metastasis in the brain, and 'derived from: brain' alone reads as a brain line."""
        said = []
        for name, kind, xrefs in CellosaurusAdapter._sites(cl):
            name = name or ", ".join(x.get("label") or "" for x in xrefs)
            if name:
                said.append(f"{name} (metastatic site)" if kind.casefold() == "metastatic" else name)
        return ", ".join(dict.fromkeys(said))

    @staticmethod
    def _linked(cl: dict) -> list[dict]:
        """Species, tissue and the donor's disease, as the record gives them."""
        out = []

        def add(relation: str, x: Any, **more: str) -> None:
            curie = iri_to_curie(x.get("iri") or "") if isinstance(x, dict) else None
            if curie:
                curie = curie.replace("NCBITAXON:", "NCBITaxon:")  # the prefix as every other ID here writes it
                row = {"relation": relation, "id": curie, "label": x.get("label") or "", "source": "cellosaurus"}
                out.append(row | {k: v for k, v in more.items() if v})

        for sp in _as_list(cl.get("species-list")):
            add("species of origin", sp)
        for name, kind, xrefs in CellosaurusAdapter._sites(cl):
            for x in xrefs:
                # With the record's own words for the site, and whether the line came from the tissue itself
                # or from a metastasis found there: the anatomy term alone does not say which.
                add("derived from", x, site=name, site_type=kind)
        for d in _as_list(cl.get("disease-list")):
            add("disease of the donor", d)
        return list({(r["relation"], r["id"], r.get("site_type", "")): r for r in out}.values())

    def _term(self, cl: dict, rank: int = 0) -> TermDetail | None:
        ac = next((a.get("value") for a in _as_list(cl.get("accession-list")) if a.get("type") == "primary"), None)
        label, synonyms = self._names(cl)
        if not ac or not label:
            return None
        linked = self._linked(cl)

        def said(relation: str) -> str:
            return ", ".join(dict.fromkeys(r["label"] for r in linked if r["relation"] == relation and r["label"]))

        about = [
            str(cl.get("category") or "Cell line"),
            f"species: {said('species of origin')}" if said("species of origin") else "",
            f"derived from: {self._from(cl)}" if self._from(cl) else "",
            f"the donor had: {said('disease of the donor')}" if said("disease of the donor") else "",
        ]
        xrefs = [
            c
            for x in _as_list(cl.get("xref-list"))
            if isinstance(x, dict) and x.get("database") == "CLO" and (c := iri_to_curie(x.get("iri") or ""))
        ]
        return TermDetail(
            curie=f"Cellosaurus:{ac}",
            label=label,
            ontology="cellosaurus",
            definition="; ".join(a for a in about if a)[:600],
            synonyms=synonyms[:16],
            xrefs=xrefs,
            score=1.0 / (1 + rank),
            source=self.spec.id,
            related=linked,
        )

    async def search(self, query, kind, limit=5):
        name = self._TAIL.sub("", query.strip()).replace('"', " ").replace("\\", " ").strip()
        names = [name]
        words = name.split()
        # 'A549 human lung epithelial cells', 'Jurkat T cells', 'NIH 3T3 fibroblasts': a line's name comes first
        # and looks like one (a capital or a digit). Only an exact name or synonym is accepted for it below.
        for n in (" ".join(words[:2]) if len(words) > 2 else "", words[0] if len(words) > 1 else ""):
            if any(ch.isdigit() or ch.isupper() for ch in n):
                names.append(n)
        for n in dict.fromkeys(names):
            found = await self._named(n, limit)
            if found:
                return found
        return []

    async def _named(self, name: str, limit: int) -> list[Candidate]:
        """The lines whose name (first) or a synonym is exactly this, however it is spaced or hyphenated."""
        key = self._compact(name)
        if len(key) < 2:
            return []
        data = await self._get(
            "/search/cell-line",
            # Oldest accessions first: the parent line was registered before the sublines made from it.
            {"q": f'idsy:"{name}"', "fields": "id,ac,sy,ox,di,ca", "rows": 50, "sort": "ac asc", "format": "json"},
        )
        by_name, by_synonym = [], []
        for cl in _as_list(_dig(data, "Cellosaurus.cell-line-list")):
            if not isinstance(cl, dict):
                continue
            label, synonyms = self._names(cl)
            # Two lines with one name are told apart in brackets: 'BJ [Human fibroblast]', 'BJ [Human leukemia]'.
            if key in (self._compact(label), self._compact(label.split(" [")[0])):
                by_name.append(cl)
            elif any(self._compact(s) == key for s in synonyms):
                by_synonym.append(cl)
        terms = [t for i, cl in enumerate([*by_name, *by_synonym][:limit]) if (t := self._term(cl, i))]
        return [Candidate(**t.model_dump(include=set(Candidate.model_fields))) for t in terms]

    async def get(self, curie):
        ac = curie.split(":", 1)[-1].upper().replace("CVCL:", "CVCL_")
        if not self._ACCESSION.fullmatch(ac):
            return None
        data = await self._get(f"/cell-line/{ac}", {"fields": "id,ac,sy,ox,di,ca,site,dr", "format": "json"})
        found = _as_list(_dig(data, "Cellosaurus.cell-line-list"))
        return self._term(found[0]) if found and isinstance(found[0], dict) else None


class RestJsonAdapter(Adapter):
    """Any JSON search API, described in YAML params (see the uniprot entry in sources.yaml)."""

    def _fill(self, template: Any, **values) -> Any:
        if isinstance(template, str):
            return template.format(**values)
        if isinstance(template, dict):
            return {k: self._fill(v, **values) for k, v in template.items()}
        return template

    def _candidate(self, item: dict, rank: int) -> Candidate | None:
        p = self.spec.params
        ident = _dig(item, p.get("id"))
        if not ident:
            return None
        prefix = p.get("id_prefix") or self.spec.id
        curie = str(ident) if ":" in str(ident) else f"{prefix}:{ident}"
        return Candidate(
            curie=curie,
            label=str(_dig(item, p.get("label")) or ""),
            ontology=prefix.lower(),
            definition=str(_dig(item, p.get("definition")) or "")[:600],
            synonyms=[str(s) for s in _as_list(_dig(item, p.get("synonyms")))][:12],
            score=1.0 / (1 + rank),
            source=self.spec.id,
        )

    async def search(self, query, kind, limit=5):
        p = self.spec.params
        if not p.get("search_path"):
            return []
        data = await self._get(p["search_path"], self._fill(p.get("search_params") or {}, query=query, limit=limit))
        items = _dig(data, p.get("results")) if p.get("results") else data
        return [
            c for i, it in enumerate(_as_list(items)[:limit]) if isinstance(it, dict) and (c := self._candidate(it, i))
        ]

    async def get(self, curie):
        p = self.spec.params
        if not p.get("get_path"):
            return None
        data = await self._get(self._fill(p["get_path"], id=curie.split(":", 1)[-1]))
        item = _dig(data, p.get("get_result")) if p.get("get_result") else data
        c = self._candidate(item, 0) if isinstance(item, dict) else None
        return TermDetail(**c.model_dump()) if c else None


class QuickGOAdapter(Adapter):
    """Gene Ontology annotations (EBI QuickGO): is this gene product annotated to this GO term or a
    descendant of it? For checking 'gene X does Y' statements. Any species, by UniProt accession."""

    async def search(self, query, kind, limit=5):
        return []  # not a term search: used by check_consistency

    async def annotations(self, uniprot: str, go_id: str, limit: int = 25) -> dict:
        acc = uniprot.split(":", 1)[-1]
        data = await self._get(
            "/annotation/search",
            {
                "geneProductId": f"UniProtKB:{acc}",
                "goId": go_id,
                "goUsage": "descendants",
                "goUsageRelationships": "is_a,part_of,occurs_in",
                "limit": limit,
            },
        )
        rows = (data or {}).get("results") or []
        positive = [r for r in rows if not str(r.get("qualifier") or "").startswith("NOT")]
        negative = [r for r in rows if str(r.get("qualifier") or "").startswith("NOT")]

        def brief(r: dict) -> dict:
            return {
                "go_id": r.get("goId"),
                "qualifier": r.get("qualifier"),
                "evidence": r.get("goEvidence"),
                "eco": r.get("evidenceCode"),
                "reference": r.get("reference"),
                "assigned_by": r.get("assignedBy"),
            }

        return {
            "hits": int((data or {}).get("numberOfHits") or 0),
            "positive": [brief(r) for r in positive[:8]],
            "negated": [brief(r) for r in negative[:8]],
        }


class CuratedTableAdapter(Adapter):
    """A curated table published as a file (TSV) rather than an API: downloaded once a day, then indexed in
    memory. Not a term search; it adds curated links to terms that were already grounded."""

    key_column = "disease_id"

    RETRY_AFTER = 600.0  # after a failed download, wait this long before trying again

    def __init__(self, spec: SourceSpec, timeout: float, key: str | None = None):
        super().__init__(spec, timeout, key)
        self._client.timeout = httpx.Timeout(max(timeout, 120.0), connect=10.0)  # a big file, but fail fast if down
        self._index: dict[str, list[dict]] | None = None
        self._loaded = 0.0
        self._failed = -self.RETRY_AFTER
        self._load_lock = asyncio.Lock()

    async def search(self, query, kind, limit=5):
        return []

    def _build_index(self, text: str) -> dict[str, list[dict]]:
        index: dict[str, list[dict]] = {}
        for row in csv.DictReader(io.StringIO(text), delimiter="\t"):
            if row.get(self.key_column):
                index.setdefault(row[self.key_column], []).append(row)
        return index

    async def rows_for(self, curie: str) -> list[dict]:
        return (await self._ensure_index()).get(curie, [])

    async def _ensure_index(self) -> dict[str, list[dict]]:
        """The parsed file: downloaded once a day; after a failure, yesterday's copy (or an error) for a while."""
        async with self._load_lock:
            now = time.monotonic()
            if self._index is None or now - self._loaded > 86400:
                if now - self._failed < self.RETRY_AFTER:
                    if self._index is None:
                        raise SourceError(f"{self.spec.id}: download failed recently; trying again in a few minutes")
                else:
                    try:
                        text = await self._request("GET", self.spec.params.get("file") or self.base, text=True)
                        if not text:
                            raise SourceError(f"{self.spec.id}: the file is missing or empty")
                        try:
                            index = self._build_index(text)
                        except Exception as exc:
                            raise SourceError(f"{self.spec.id}: the file no longer parses ({exc})") from exc
                        if not index:  # the format changed under us: nothing recognisable in it
                            raise SourceError(f"{self.spec.id}: the file parsed to nothing; has its format changed?")
                    except Exception:
                        self._failed = time.monotonic()
                        self._cache.clear()
                        if self._index is None:
                            raise
                        index = None  # keep yesterday's copy rather than nothing
                    if index:
                        self._index, self._loaded = index, time.monotonic()
                    self._cache.clear()  # the parsed index is kept; the raw file is not
        return self._index or {}


class MaxoAnnotationsAdapter(CuratedTableAdapter):
    """Monarch's curated disease -> medical action annotations (MAxO): treatments, procedures and
    diagnostics for a MONDO disease, each with the phenotype it targets, a relation and a PMID."""

    key_column = "disease_id"

    async def for_disease(self, mondo: str) -> list[dict]:
        out = []
        for r in await self.rows_for(mondo):
            out.append(
                {
                    "relation": r.get("relation") or "related to",
                    "id": r.get("maxo_id"),
                    "label": r.get("maxo_name") or "",
                    "source": "maxo-annotations",
                    "for_phenotype": r.get("hpo_id") or None,
                    "evidence": r.get("evidence") or None,
                    "reference": r.get("source_id") or None,
                }
            )
        return [x for x in out if x["id"]]


class DisMechAdapter(CuratedTableAdapter):
    """DisMech (Monarch): curated, cited disease-mechanism pages. Adds a link to a disease's mechanism page,
    its curated definition and the papers it cites."""

    key_column = "mondo_id"

    async def for_disease(self, mondo: str) -> dict | None:
        rows = await self.rows_for(mondo)
        if not rows:
            return None
        r = rows[0]
        return {
            "relation": "mechanism described in",
            "id": r.get("dismech_url"),
            "label": f"DisMech: {r.get('mondo_label') or mondo}",
            "source": "dismech",
            "summary": (r.get("dismech_definition") or "")[:600],
            "references": [p for p in (r.get("dismech_pmids") or "").split("|") if p][:8],
        }


class GeneSetsAdapter(Adapter):
    """genesets (Monarch): the GO terms curators judged core to the gene sets of a disease, cell type, phenotype or
    chemical. A copy of part of it comes with BioGrounder (data/genesets.tsv, made by scripts/update_genesets.py),
    because its own files are one for each gene set."""

    SHOWN = 8
    ORDER: ClassVar[dict[str, int]] = {"high": 0, "medium": 1, "low": 2}
    _index: dict[str, list[dict]] | None = None

    async def search(self, query, kind, limit=5):
        return []

    @staticmethod
    def _read() -> str:
        return (files("biogrounder") / "data" / "genesets.tsv").read_text(encoding="utf-8")

    async def for_term(self, curie: str) -> list[dict]:
        """The core GO terms of this term's gene sets, those that most of the sets share first."""
        if self._index is None:
            index: dict[str, list[dict]] = {}
            for row in csv.DictReader(
                io.StringIO(self._read().split("\n", 1)[-1]), delimiter="\t", quoting=csv.QUOTE_NONE
            ):
                index.setdefault(row["context_id"], []).append(row)
            if not index:
                raise SourceError(f"{self.spec.id}: its table is empty")
            self._index = index
        rows = []
        for r in self._index.get(curie, []):
            sets = r["gene_sets"].split("|")
            place = (-len(sets), self.ORDER.get(r["confidence"], 3), r["aspect"] != "biological_process", r["go_id"])
            link = {
                "relation": "core to its curated gene sets",
                "id": r["go_id"],
                "label": r["go_label"],
                "source": "genesets",
                "confidence": r["confidence"],
                "gene_sets": sets[:5],
                "gene_set_count": len(sets),
                "references": [p for p in r["pmids"].split("|") if p][:8],
            }
            rows.append((place, link))
        return [link for _, link in sorted(rows, key=lambda r: r[0])[: self.SHOWN]]


def _words(name: str) -> str:
    """'OrganOnChip' -> 'organ on chip', 'QSARModel' -> 'qsar model', 'ThreeDCellCulture' -> '3d cell culture'."""
    parts = re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+", name)
    text = " ".join(parts).lower()
    text = text.replace("three d ", "3d ").replace("two d ", "2d ").replace("co culture", "co-culture")
    return text.replace(" on chip", "-on-chip")


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower().replace("-", " "))
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words if w not in {"a", "an", "the", "of"}}


class NamoAdapter(CuratedTableAdapter):
    """NAMO, the New Approach Methodology Ontology and Schema (Monarch): kinds of model system used in place
    of animal testing - organoids, organ-on-chip and tissue-on-chip systems, cell-free assays, in-silico models
    (QSAR, PBPK, digital twins, machine learning). Published as a LinkML schema, not in OLS, so the schema is
    downloaded once a day and its model-system classes are searched here. IDs are written namo:ClassName."""

    ROOTS: ClassVar[frozenset[str]] = frozenset({"ModelSystem", "FunctionalAssay"})

    def _build_index(self, text: str) -> dict[str, list[dict]]:
        schema = _load_yaml(text) or {}
        if not isinstance(schema, dict):
            raise ValueError("not a LinkML schema")
        classes = schema.get("classes") or {}
        base = (schema.get("prefixes") or {}).get("namo", "https://w3id.org/monarch-initiative/namo/")

        def under_root(name: str) -> bool:
            seen = set()
            while name and name not in seen:
                if name in self.ROOTS:
                    return True
                seen.add(name)
                name = (classes.get(name) or {}).get("is_a") or ""
            return False

        index: dict[str, list[dict]] = {}
        for name, c in classes.items():
            c = c or {}
            if not under_root(name) or c.get("abstract"):
                continue
            label = _words(name)
            synonyms = list(c.get("aliases") or [])
            if "-on-chip" in label:
                synonyms += [label.replace("-on-chip", " on chip"), label.replace("-on-chip", "-on-a-chip")]
            mappings = [m for k in ("exact_mappings", "close_mappings") for m in (c.get(k) or [])]
            index[f"namo:{name}"] = [
                {
                    "curie": f"namo:{name}",
                    "label": label,
                    "definition": (c.get("description") or "").strip(),
                    "synonyms": synonyms,
                    "xrefs": mappings,
                    "parent": c.get("is_a") or "",
                    "iri": base + name,
                }
            ]
        return index

    @staticmethod
    def _detail(r: dict, score: float = 1.0) -> TermDetail:
        return TermDetail(
            curie=r["curie"],
            label=r["label"],
            ontology="namo",
            definition=r["definition"],
            synonyms=r["synonyms"],
            xrefs=r["xrefs"],
            score=round(score, 3),
            source="namo",
            iri=r["iri"],
        )

    async def search(self, query, kind, limit=5):
        q = _tokens(query)
        if not q:
            return []
        scored = []
        for (r,) in (await self._ensure_index()).values():
            names = [r["label"], *r["synonyms"]]
            if any(_tokens(n) == q for n in names):
                score = 1.0
            else:
                label = _tokens(r["label"])
                overlap = len(q & label) / len(q | label)
                in_definition = len(q & _tokens(r["definition"])) / len(q)
                score = max(0.9 * overlap, 0.5 * in_definition if in_definition >= 0.75 else 0.0)
            if score >= 0.3:
                scored.append((score, r))
        scored.sort(key=lambda x: (-x[0], x[1]["label"]))
        return [self._detail(r, score) for score, r in scored[:limit]]

    async def get(self, curie):
        rows = (await self._ensure_index()).get(curie)
        return self._detail(rows[0]) if rows else None


class NCBIOrthologsAdapter(Adapter):
    """NCBI's ortholog data (NCBI Datasets): which gene of one species is the recorded orthologue of a gene of
    another. Not a term search: used to label a gene as the counterpart of the text's own."""

    async def orthologs(self, gene: str, taxa: Collection[int]) -> list[Counterpart]:
        """The genes of these taxa NCBI pairs with this one. None recorded is an empty list, as it is for a
        taxon that has no such genes at all (a virus)."""
        ident = gene.split(":", 1)[-1]
        if not ident.isdigit() or not taxa:
            return []
        asked = "&".join(f"taxon_filter={t}" for t in sorted(taxa))
        data = await self._get(f"/gene/id/{ident}/orthologs?{asked}")
        out = []
        for report in (data or {}).get("reports") or []:
            g = report.get("gene") or {}
            if str(g.get("gene_id") or "").isdigit() and str(g["gene_id"]) != ident:
                out.append(
                    Counterpart(
                        species=g.get("taxname") or f"taxon {g.get('tax_id')}",
                        taxon=f"NCBITaxon:{g.get('tax_id')}",
                        gene=f"NCBIGene:{g['gene_id']}",
                        symbol=g.get("symbol") or "",
                        source=self.spec.id,
                    )
                )
        return out[:5]


class ProteinNamesAdapter(Adapter):
    """UniProt's protein names, for the gene that makes the protein: 'IFN-gamma' is IFNG. Texts name proteins,
    and gene databases list few of their names. Only a reviewed protein that has the whole name counts (its
    receptor, 'IFN-gamma receptor 1', does not), and only one that a single gene makes."""

    def __init__(self, spec, timeout, genes: GeneClient, store: KnowledgeStore):
        super().__init__(spec, timeout)
        self.genes, self.store = genes, store

    @staticmethod
    def _names(protein: dict) -> list[str]:
        """Its recommended and other names, short ones too; not those of the parts it is cut into."""
        said = protein.get("proteinDescription") or {}
        out = []
        for n in [said.get("recommendedName") or {}, *(said.get("alternativeNames") or [])]:
            out += [x.get("value") for x in (n.get("fullName") or {}, *(n.get("shortNames") or []))]
        return [x for x in out if x]

    async def _named(self, name: str) -> list[tuple[str, list[str]]]:
        """(gene, the protein's names) for each protein of this name in the species genes are searched in."""
        taxa = searched_taxa(str(self.store.config.get("gene_species", "human,mouse")))
        ways = [w.replace('"', " ").replace("\\", " ") for w in spellings(name)[:4]]
        asked = " OR ".join(f'protein_name:"{w}"' for w in ways)
        where = " OR ".join(f"organism_id:{t}" for t in taxa)
        data = await self._get(
            "/uniprotkb/search",
            {
                "query": f"({asked}) AND reviewed:true" + (f" AND ({where})" if where else ""),
                "fields": "accession,protein_name,organism_id,xref_geneid",
                "format": "json",
                "size": 25,
            },
        )
        out = []
        for p in (data or {}).get("results") or []:
            refs = p.get("uniProtKBCrossReferences") or []
            ids = {str(x.get("id")) for x in refs if x.get("database") == "GeneID"}
            names = self._names(p)
            if len(ids) == 1 and how_named((name,), "", "", names):
                taxon = (p.get("organism") or {}).get("taxonId")
                out.append((taxa.index(taxon) if taxon in taxa else len(taxa), f"NCBIGene:{ids.pop()}", names))
        return [(gene, names) for _, gene, names in sorted(out, key=lambda x: x[0])]

    async def search(self, query, kind, limit=5):
        q = query.strip()
        if not q:
            return []
        # Not asked when the gene search has the answer: UniProt turns away those who ask much.
        species = str(self.store.config.get("gene_species", "human,mouse"))
        apart = parts(q)
        try:
            known = await self.genes.search(q, species=species)
        except httpx.HTTPError as exc:
            raise SourceError(f"{self.spec.id}: the gene search did not answer ({type(exc).__name__})") from exc
        if known:
            symbols = [symbol_and_name(c.label)[0] for c in known]
            if how_named((q,), symbols[0], "", []) == OFFICIAL:
                return []
            same = [c for c, s in zip(known, symbols, strict=True) if s.casefold() == symbols[0].casefold()]
            if len(same) >= len(searched_taxa(species)) and all(
                likeness(c.label, c.synonyms, (q,)) > 0.5 for c in same
            ):
                return []
            if apart and all(any(likeness(c.label, c.synonyms, (p,)) > 0.5 for c in known) for p in apart):
                return []
        wanted = (q,)
        found = await self._named(q)
        if not found and apart:
            wanted = tuple(apart)
            found = [x for group in await asyncio.gather(*(self._named(p) for p in apart)) for x in group]
        named = {}
        for gene, names in found:
            named.setdefault(gene, names)
        try:
            records = await asyncio.gather(*(self.genes.get(g) for g in list(named)[:limit]))
        except httpx.HTTPError as exc:
            raise SourceError(f"{self.spec.id}: the gene's record was not read ({type(exc).__name__})") from exc
        out = []
        for gene in records:
            if gene is not None:
                said = [n for n in named[gene.curie] if how_named(wanted, "", "", [n])]
                names = list(dict.fromkeys([*said, *gene.synonyms]))[:12]
                out.append(
                    gene.model_copy(update={"synonyms": names, "score": 1.0 / (1 + len(out)), "source": self.spec.id})
                )
        return out


ADAPTERS = {
    "namo": NamoAdapter,
    "ncbi_orthologs": NCBIOrthologsAdapter,
    "quickgo": QuickGOAdapter,
    "maxo_annotations": MaxoAnnotationsAdapter,
    "dismech": DisMechAdapter,
    "genesets": GeneSetsAdapter,
    "mydisease": MyDiseaseAdapter,
    "monarch": MonarchAdapter,
    "mychem": MyChemAdapter,
    "reactome": ReactomeAdapter,
    "ncbi_taxonomy": NCBITaxonomyAdapter,
    "bioportal": BioPortalAdapter,
    "cellosaurus": CellosaurusAdapter,
    "myvariant": MyVariantAdapter,
    "rest_json": RestJsonAdapter,
}
ORTHOLOG_SECONDS = 8.0  # the most time an answer waits for its genes' counterpart labels
ORTHOLOG_REST = 300.0  # after a failure it is not asked again for this long: an outage is waited for once
OF_GENES = {"protein_names", "pubtator", "pubtator_text"}  # adapters that are also given the gene search
CORE = {"ols", "mygene"}  # always searched through kind_ontologies; listed so the AI sees them


# ====================================================================== registry
class SourceRegistry:
    def __init__(self, store: KnowledgeStore, ols: OLSClient, genes: GeneClient, timeout: float = 30.0):
        self.store, self.ols, self.genes, self.timeout = store, ols, genes, timeout
        self._adapters: dict[str, tuple[str, Adapter]] = {}
        self._scans: dict[str, tuple[float, asyncio.Task]] = {}
        self._specs: tuple[list, list[SourceSpec]] | None = None
        self._orthologs_failed: tuple[float, str] | None = None  # when, and why

    async def aclose(self) -> None:
        await asyncio.gather(*(a.aclose() for _, a in self._adapters.values()), return_exceptions=True)
        self._adapters.clear()

    # ------------------------------------------------------------ catalogue
    def specs(self) -> list[SourceSpec]:
        raw_list = self.store.list_sources_raw()  # cached by the store until sources.yaml changes
        if self._specs is not None and self._specs[0] is raw_list:
            return self._specs[1]
        out = []
        for raw in raw_list:
            try:
                out.append(SourceSpec(**raw))
            except Exception:
                continue  # a malformed entry is skipped, not fatal
        self._specs = (raw_list, out)
        return out

    def spec(self, source_id: str) -> SourceSpec | None:
        return next((s for s in self.specs() if s.id == source_id), None)

    def _key(self, spec: SourceSpec) -> tuple[str | None, str | None]:
        if not spec.key:
            return None, None
        return credentials.get_key(spec.id, spec.key.env)

    def state(self, spec: SourceSpec) -> dict:
        """Is it usable right now, and if not, why and how to fix it."""
        known = spec.adapter in ADAPTERS or spec.adapter in CORE or spec.adapter in OF_GENES
        key, where = self._key(spec)
        if not known:
            return {"active": False, "reason": f"unknown adapter '{spec.adapter}'"}
        if not spec.enabled:
            return {"active": False, "reason": "disabled in sources.yaml"}
        if spec.key and spec.key.required and not key:
            return {"active": False, "reason": "needs an API key", "how_to_enable": key_help(spec)}
        st = {"active": True}
        if spec.key:
            st["key"] = f"found ({where})" if key else "none (optional)"
        return st

    def catalogue(self, brief: bool = False) -> list[dict]:
        out = []
        for s in self.specs():
            st = self.state(s)
            if brief:
                out.append({"id": s.id, "helps_with": s.helps_with, "kinds": s.kinds, "active": st["active"]})
                continue
            d = s.model_dump(exclude={"params", "key", "adapter", "url"}, exclude_defaults=True)
            d.update(st)
            if s.key:
                d["key_required"] = s.key.required
            out.append(d)
        return out

    # ------------------------------------------------------------ adapters
    def adapter(self, source_id: str) -> Adapter | None:
        spec = self.spec(source_id)
        if spec is None or not self.state(spec)["active"]:
            return None
        key, _ = self._key(spec)
        fingerprint = f"{spec.model_dump_json()}|{bool(key)}|{hash(key)}"
        cached = self._adapters.get(spec.id)
        if cached and cached[0] == fingerprint:
            return cached[1]
        if spec.adapter == "ols":
            a: Adapter = OLSAdapter(spec, self.timeout, self.ols, self.store)
        elif spec.adapter == "mygene":
            a = MyGeneAdapter(spec, self.timeout, self.genes, self.store)
        elif spec.adapter == "protein_names":
            a = ProteinNamesAdapter(spec, self.timeout, self.genes, self.store)
        elif spec.adapter == "pubtator":
            a = PubTatorAdapter(spec, self.timeout, self.genes, self.store, self.adapter)
        elif spec.adapter == "pubtator_text":
            name = re.sub(r"[^A-Za-z0-9_-]", "_", spec.id)
            kept = self.store.runs_dir / "scans" / f"{name}.json"  # beside the saved runs: local, not committed
            a = PubTatorTextAdapter(spec, self.timeout, self.genes, self.adapter, kept)
        else:
            a = ADAPTERS[spec.adapter](spec, self.timeout, key)
        if cached:
            with contextlib.suppress(RuntimeError):
                task = asyncio.get_running_loop().create_task(cached[1].aclose())
                _CLOSING.add(task)
                task.add_done_callback(_CLOSING.discard)
        self._adapters[spec.id] = (fingerprint, a)
        return a

    async def counterparts(
        self, genes: Collection[str], taxa: Collection[int]
    ) -> tuple[dict[str, list[Counterpart]], str]:
        """For each gene, the genes of these taxa it is the recorded orthologue of. A gene that could not be
        looked up is not in the answer, and the second value says why. It never fails and never takes long: a
        label that is missing is said to be missing, and the answer goes out."""
        genes = list(dict.fromkeys(genes))
        adapter = self.adapter("ncbi_orthologs")
        if not genes or not taxa or not isinstance(adapter, NCBIOrthologsAdapter):
            return {}, ""
        if self._orthologs_failed and time.monotonic() - self._orthologs_failed[0] < ORTHOLOG_REST:
            return {}, self._orthologs_failed[1]
        tasks = {g: asyncio.ensure_future(adapter.orthologs(g, taxa)) for g in genes}
        try:
            done, _ = await asyncio.wait(tasks.values(), timeout=ORTHOLOG_SECONDS)
        finally:
            for t in tasks.values():
                t.cancel()
        out: dict[str, list[Counterpart]] = {}
        why = ""
        for g, t in tasks.items():
            if t not in done:
                why = why or f"ncbi_orthologs did not answer within {ORTHOLOG_SECONDS:g} s"
            elif (exc := t.exception()) is not None:
                why = why or (str(exc) if isinstance(exc, SourceError) else f"ncbi_orthologs: {type(exc).__name__}")
            else:
                out[g] = t.result()
        self._orthologs_failed = (time.monotonic(), why) if why and not out else None
        return out, why

    def helpers_for(self, kind: str) -> list[SourceSpec]:
        """Active outside helpers (not the core OLS/MyGene search) that cover this kind."""
        return [
            s
            for s in self.specs()
            if s.id not in CORE and s.adapter not in CORE and s.covers(kind) and self.state(s)["active"]
        ]

    def in_ols(self, ontologies: list[str]) -> list[str]:
        """The ontologies of a kind that OLS serves: not genes (MyGene), and not IDs an outside source is the
        authority for (Reactome, Cellosaurus, ...), which config.yaml may list to set the order of preference."""
        outside = {
            o.lower() for s in self.specs() if s.adapter not in CORE and self.state(s)["active"] for o in s.own_ids
        }
        # Cellosaurus is never in OLS, whether or not its source is switched on.
        return [o for o in ontologies if o not in ("ncbigene", "cellosaurus") and o.lower() not in outside]

    def owner_of(self, curie: str) -> SourceSpec | None:
        return next((s for s in self.specs() if s.owns(curie) and self.state(s)["active"]), None)

    # ------------------------------------------------------------ operations
    async def ask(self, source_id: str, query: str, kind: str = "other", limit: int = 5) -> dict:
        spec = self.spec(source_id)
        if spec is None:
            return {"error": f"no source '{source_id}'", "sources": [s.id for s in self.specs()]}
        st = self.state(spec)
        if not st["active"]:
            return {
                "error": f"{source_id} is not active: {st['reason']}",
                **({"how_to_enable": st["how_to_enable"]} if "how_to_enable" in st else {}),
            }
        try:
            cands = await self.adapter(source_id).search(query, kind, limit=max(1, min(limit, 20)))
        except (SourceError, httpx.HTTPError) as exc:
            said = str(exc) if isinstance(exc, SourceError) else f"{source_id}: {type(exc).__name__}"
            return {"error": said, "answered": False}
        return {
            "source": source_id,
            "query": query,
            "kind": kind,
            "candidates": [c.model_dump(exclude={"prior", "prior_note"}) for c in cands],
            **({"warning": cands.why} if isinstance(cands, Partial) else {}),
            "note": "Outside answers are suggestions: IDs are verified again when an analysis is recorded.",
        }

    async def resolve(self, curie: str) -> TermDetail | None:
        """Look one ID up in the service that is the authority for it (OLS unless a source owns the prefix)."""
        if curie.startswith("NCBIGene:"):
            c = await self.genes.get(curie)
            return TermDetail(**c.model_dump()) if c else None
        owner = self.owner_of(curie)
        if owner is not None and owner.adapter not in CORE:
            a = self.adapter(owner.id)
            return await a.get(curie) if a else None
        return await self.ols.get_term(curie)

    def _annotators(self) -> list[tuple[str, Adapter]]:
        out = []
        for s in self.specs():
            a = self.adapter(s.id) if s.id not in CORE else None
            if a is not None and a.can_annotate:
                out.append((s.id, a))
        return out

    def annotators_active(self) -> bool:
        return bool(self._annotators())

    def batch_annotator(self) -> tuple[str, Adapter] | None:
        """The active annotator that takes many texts in one job (PubTator's text queue), if there is one."""
        return next(((sid, a) for sid, a in self._annotators() if hasattr(a, "annotate_many")), None)

    async def annotate(
        self, text: str, fast_only: bool = False, slow_only: bool = False, kept_only: bool = False
    ) -> dict:
        """Run the active text annotators over the text, in parallel, and wait for them. With kept_only a slow
        annotator is not asked: only what it found for this text earlier, and kept, is given."""
        hints: list[Hint] = []
        notes: list[str] = []
        failed: list[dict] = []
        annotators = [
            (sid, a) for sid, a in self._annotators() if not (fast_only and a.slow) and not (slow_only and not a.slow)
        ]
        used = [sid for sid, _ in annotators]

        async def ask(a: Adapter) -> list[Hint] | None:
            if kept_only and a.slow:
                return await a.annotate_kept(text) if hasattr(a, "annotate_kept") else None
            return await a.annotate(text)

        results = await asyncio.gather(*(ask(a) for _, a in annotators), return_exceptions=True)
        for (sid, _), res in zip(annotators, results, strict=False):
            if isinstance(res, BaseException):
                notes.append(str(res) if isinstance(res, SourceError) else f"{sid}: {type(res).__name__}")
                failed.append(
                    {
                        "source": sid,
                        "error": (str(res) if isinstance(res, SourceError) else "")[:200] or type(res).__name__,
                    }
                )
            elif res is None:
                notes.append(
                    f"{sid}: this text has no kept scan, and an analysis does not queue one "
                    "(literature.scan_in_analysis is false in config.yaml). Scan it (scan_many_texts, or "
                    "`biogrounder scan-many`), then take the result into the run with complete_run_from_scan"
                )
            else:
                hints += res
                if isinstance(res, Partial):
                    notes.append(f"{sid}: {res.missing} ({res.why})")
                    failed.append({"source": sid, "error": res.why[:200], "missing": res.missing})
        inactive = [s.id for s in self.specs() if s.key and s.key.required and not self.state(s)["active"]]
        out: dict = {"annotators": used, "hints": [h.model_dump() for h in hints]}
        if notes:
            out["warnings"] = notes
        if failed:
            out["failed"] = failed
        if not used and not (fast_only or slow_only):
            out["note"] = "No text annotator is active." + (
                f" {', '.join(inactive)} needs an API key: ask a person to run "
                f"`biogrounder keys set {inactive[0]}` in a terminal."
                if inactive
                else ""
            )
        return out

    # ------------------------------------------------------------ background scans (slow annotators)
    def start_scan(self, text: str, kept_only: bool = False) -> str:
        import uuid

        now = time.monotonic()
        for sid, (t0, task) in list(self._scans.items()):  # forget scans older than an hour
            if now - t0 > 3600:
                task.cancel()
                del self._scans[sid]
        scan_id = uuid.uuid4().hex[:12]
        asked = self.annotate(text, kept_only=True) if kept_only else self.annotate(text)
        self._scans[scan_id] = (now, asyncio.get_running_loop().create_task(asked))
        return scan_id

    async def scan_result(self, scan_id: str, wait_seconds: float = 0) -> dict:
        entry = self._scans.get(scan_id)
        if entry is None:
            return {"error": f"no scan '{scan_id}' (scans are kept for an hour, in this server process)"}
        t0, task = entry
        if not task.done() and wait_seconds > 0:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=wait_seconds)
        if not task.done():
            return {
                "scan_id": scan_id,
                "status": "running",
                "elapsed_seconds": round(time.monotonic() - t0),
                "next": f"call get_scan_result('{scan_id}') again in a little while (PubTator often needs 1-3 minutes)",
            }
        try:
            return {"scan_id": scan_id, "status": "done", **task.result()}
        except Exception as exc:
            return {"scan_id": scan_id, "status": "failed", "error": str(exc)}

    # ------------------------------------------------------------ literature connections
    def literature(self) -> PubTatorLiterature | None:
        a = self.adapter("pubtator")
        return PubTatorLiterature(a, self.adapter) if a is not None else None


def key_help(spec: SourceSpec) -> dict:
    """What to tell a person so they can enable a source that needs a key. Never asks for the key itself."""
    k = spec.key or KeySpec()
    return {
        "source": spec.id,
        "how_to_get_a_key": k.how_to_get or spec.docs,
        "store_it": f"biogrounder keys set {spec.id}",
        "or_set_env": k.env,
        "important": "Run the command in a terminal; it asks for the key with hidden input and keeps it in the "
        "system credential store. Do not paste API keys into the chat.",
    }
