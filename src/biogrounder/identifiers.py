"""Identifiers already written in a description: find them, then say what each one refers to.

"OMIM 219700", "rs113993960", "ICD-10 E84.0", "CAS 60-18-4", "MONDO:0010679", "ENSG00000116044" ...
Patterns and how to resolve them live in knowledge/config.yaml (identifier_patterns); this module
only knows how to run a regex and the handful of lookup kinds ("via") the YAML can name.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Collection
from typing import Any

from .genes import GeneClient
from .knowledge import KnowledgeStore
from .sources import MyChemAdapter, MyDiseaseAdapter, SourceError, SourceRegistry


def cas_ok(cas: str) -> bool:
    """CAS registry numbers carry a check digit; this drops dates and ranges that look like them."""
    digits = cas.replace("-", "")
    body, check = digits[:-1], int(digits[-1])
    return sum(int(d) * (i + 1) for i, d in enumerate(reversed(body))) % 10 == check


CHECKS = {"cas": cas_ok}


def _fill(template: str, groups: tuple) -> str:
    out = template
    for i, g in enumerate(groups, start=1):
        out = out.replace("{" + str(i) + "}", g or "")
    return out


def codes_from_xrefs(xrefs: list[str], systems: dict[str, list[str]]) -> dict[str, list[str]]:
    """Group a term's cross-references into named code systems: {'OMIM': ['310200'], 'ICD-10-CM': ['E84']}."""
    lookup: list[tuple[str, str]] = [(alias.lower(), name) for name, aliases in systems.items() for alias in aliases]
    out: dict[str, list[str]] = {}
    for x in xrefs:
        if ":" not in x:
            continue
        prefix, local = x.split(":", 1)
        p = prefix.lower()
        name = next((n for a, n in lookup if p == a or p.startswith(a + "_")), None)
        if name and local and local not in out.setdefault(name, []):
            out[name].append(local)
    return {k: v for k, v in out.items() if v}


class IdentifierFinder:
    def __init__(self, store: KnowledgeStore, sources: SourceRegistry, genes: GeneClient):
        self.store, self.sources, self.genes = store, sources, genes

    def find(self, text: str) -> list[dict]:
        """Every identifier the configured patterns recognise, in text order, de-duplicated."""
        found: list[dict] = []
        seen: set[str] = set()
        taken: list[tuple[int, int]] = []
        for pat in self.store.config.get("identifier_patterns") or []:
            try:
                rx = re.compile(pat["regex"], flags=re.IGNORECASE if pat.get("ignore_case") else 0)
            except re.error, KeyError:
                continue
            check = CHECKS.get(pat.get("check", ""))
            for m in rx.finditer(text):
                if any(m.start() < e and s < m.end() for s, e in taken):
                    continue  # already claimed by an earlier, more specific pattern
                groups = m.groups()
                if check and not check(groups[0]):
                    continue
                curie = _fill(pat.get("curie", "{1}"), groups)
                if curie in seen:
                    continue
                seen.add(curie)
                taken.append((m.start(), m.end()))
                found.append(
                    {
                        "found": m.group(0),
                        "system": pat.get("system", ""),
                        "id": curie,
                        "start": m.start(),
                        "end": m.end(),
                        "_pattern": pat,
                        "_groups": groups,
                    }
                )
        found.sort(key=lambda f: f["start"])
        return found

    async def _step(self, step: dict, groups: tuple, curie: str) -> dict | None:
        via = step.get("via")
        if via == "none":
            return {"note": "recognised; not something this service resolves"}
        if via == "curie":
            t = await self.sources.resolve(curie)
            return (
                {
                    "curie": t.curie,
                    "label": t.label,
                    "ontology": t.ontology,
                    "definition": t.definition[:300],
                    "obsolete": getattr(t, "obsolete", False),
                }
                if t
                else None
            )
        if via == "disease_xref":
            md = self.sources.adapter("mydisease")
            if not isinstance(md, MyDiseaseAdapter):
                return None
            ident = curie.split(":", 1)[-1]
            c = await md.mondo_for_xref(step.get("db", ""), ident)
            note = ""
            if c is None and "." in ident:  # ICD-10 subcodes: try the parent code
                c = await md.mondo_for_xref(step.get("db", ""), ident.split(".")[0])
                note = f"matched the parent code {ident.split('.')[0]}"
            if c is None:
                return None
            return {
                "curie": c.curie,
                "label": c.label,
                "ontology": "mondo",
                "definition": c.definition[:300],
                **({"note": note} if note else {}),
            }
        if via == "gene_query":
            g = await self.genes.query_one(_fill(step.get("q", "{1}"), groups))
            return {"curie": g.curie, "label": g.label, "ontology": "ncbigene"} if g else None
        if via == "chemical_query":
            mc = self.sources.adapter("mychem")
            if not isinstance(mc, MyChemAdapter):
                return None
            hits = await mc.by_identifier(_fill(step.get("q", "{1}"), groups))
            return {"curie": hits[0].curie, "label": hits[0].label, "ontology": "chebi"} if hits else None
        if via == "source":
            res = await self.sources.ask(step.get("source", ""), groups[0], step.get("kind", "other"), 1)
            if res.get("answered") is False:
                raise SourceError(res["error"])
            cands = res.get("candidates") or []
            if not cands:
                return None
            c = cands[0]
            return {
                "curie": c["curie"],
                "label": c["label"],
                "ontology": c["ontology"],
                "definition": c.get("definition", "")[:300],
            }
        return None

    def _source_of(self, step: dict, curie: str) -> str:
        """The service a resolve step asks: for a run's list of lookups that got no answer."""
        via = step.get("via")
        if via == "curie":
            owner = self.sources.owner_of(curie)
            return owner.id if owner is not None else "ols"
        named = {"disease_xref": "mydisease", "gene_query": "mygene", "chemical_query": "mychem"}
        return named.get(str(via)) or str(step.get("source") or via)

    async def resolve(self, text: str, only: Collection[str] | None = None) -> list[dict]:
        """Find identifiers in the text and say what each refers to (or that it could not be resolved). `only`:
        just those, by the words found or the ID."""

        async def one(f: dict) -> dict:
            pat, groups = f.pop("_pattern"), f.pop("_groups")
            refers: dict[str, Any] | None = None
            for step in pat.get("resolve") or []:
                try:
                    refers = await self._step(step, groups, f["id"])
                except Exception as exc:  # one bad lookup must not sink the rest
                    refers = None
                    f.setdefault("warnings", []).append(f"{step.get('via')}: {type(exc).__name__}")
                    f.setdefault("failed", []).append(
                        {"source": self._source_of(step, f["id"]), "error": type(exc).__name__}
                    )
                if refers:
                    break
            f["refers_to"] = refers
            if refers is None:
                f["note"] = (
                    "recognised, but a source did not answer, so what it refers to is not known"
                    if f.get("warnings")
                    else "recognised, but no source could say what it refers to"
                )
            return f

        # All at once, in text order; each service still paces its own requests.
        wanted = [f for f in self.find(text) if only is None or f.get("found") in only or f.get("id") in only]
        return list(await asyncio.gather(*(one(f) for f in wanted)))
