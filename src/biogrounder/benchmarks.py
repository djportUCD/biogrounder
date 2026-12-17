"""Public benchmarks: how well does grounding match what expert curators chose?

- BC5CDR (BioCreative V CDR): 1,500 PubMed abstracts, chemicals and diseases annotated with MeSH IDs.
  Public domain (NCBI). https://ftp.ncbi.nlm.nih.gov/pub/lu/BC5CDR/
- CRAFT (Colorado Richly Annotated Full-Text corpus, v5.2.0): 97 full-text articles annotated with
  ChEBI, CL, GO, MONDO, NCBITaxon and UBERON classes (and more). Annotations CC BY 3.0.
  https://github.com/lhunter-lab/CRAFT

Two modes:
- normalize (default, needs no model): every distinct expert-annotated phrase is grounded with its kind,
  and the top candidate is compared with the experts' ID (directly, or through the candidate's
  cross-references; BC5CDR uses MeSH). Reports accuracy at 1 and at 5, per kind, and example misses.
- full (needs a server-side model): whole documents are analysed and the set of IDs found is compared with
  the set the experts annotated: precision, recall, F1.

The corpora are downloaded on first use into ~/.biogrounder/benchmarks (or BIOGROUNDER_BENCHMARK_DIR),
never into the repository.
"""

from __future__ import annotations

import asyncio
import os
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .models import Mention
from .validation import confidence_report

BC5CDR_URL = "https://ftp.ncbi.nlm.nih.gov/pub/lu/BC5CDR/CDR_{split}Set.PubTator.txt"
BC5CDR_SPLITS = {"train": "Training", "dev": "Development", "test": "Test"}
CRAFT_VERSION = "v5.2.0"
CRAFT_URL = f"https://raw.githubusercontent.com/lhunter-lab/CRAFT/{CRAFT_VERSION}/"
# CRAFT ontology -> (kind, annotation folder, file name pattern, format)
CRAFT_ONTOLOGIES: dict[str, tuple[str, str, str, str]] = {
    "CHEBI": ("chemical", "concept-annotation/CHEBI/CHEBI/Annotations", "{id}.xml", "knowtator2"),
    "CL": ("cell_type", "concept-annotation/CL/CL/Annotations", "{id}.xml", "knowtator2"),
    "GO_BP": ("biological_process", "concept-annotation/GO/GO_BP/GO_BP/Annotations", "{id}.xml", "knowtator2"),
    "GO_CC": ("cellular_component", "concept-annotation/GO/GO_CC/GO_CC/Annotations", "{id}.xml", "knowtator2"),
    "GO_MF": ("molecular_function", "concept-annotation/GO/GO_MF/GO_MF/Annotations", "{id}.xml", "knowtator2"),
    "MONDO": (
        "disease",
        "concept-annotation/MONDO/MONDO_without_genotype_annotations/knowtator-2",
        "{id}.xml",
        "knowtator2",
    ),
    "NCBITaxon": ("organism", "concept-annotation/NCBITaxon/NCBITaxon/Annotations", "{id}.xml", "knowtator2"),
    "UBERON": ("anatomy", "concept-annotation/UBERON/UBERON/knowtator", "{id}.txt.knowtator.xml", "knowtator"),
}
CORPORA = ("bc5cdr", "craft")


@dataclass
class GoldMention:
    text: str
    kind: str
    ids: list[str]  # CURIEs; a composite mention ("ocular and auditory toxicity") has several
    start: int = 0
    end: int = 0


@dataclass
class Document:
    id: str
    text: str
    mentions: list[GoldMention] = field(default_factory=list)


def cache_dir() -> Path:
    return Path(os.environ.get("BIOGROUNDER_BENCHMARK_DIR") or Path.home() / ".biogrounder" / "benchmarks")


def _read_cached(dest: Path) -> str | None:
    return dest.read_text(encoding="utf-8") if dest.exists() else None


def _save(dest: Path, content: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(content)


async def _download(client: httpx.AsyncClient, url: str, dest: Path) -> str:
    """The file from the cache, or downloaded once and cached."""
    cached = await asyncio.to_thread(_read_cached, dest)
    if cached is not None:
        return cached
    r = await client.get(url, follow_redirects=True)
    r.raise_for_status()
    await asyncio.to_thread(_save, dest, r.content)
    return r.text


# ------------------------------------------------------------------ BC5CDR
def parse_pubtator(text: str) -> list[Document]:
    """PubTator format: 'PMID|t|title', 'PMID|a|abstract', then tab-separated mentions
    (PMID, start, end, text, Chemical|Disease, MeSH IDs joined by '|', or -1 if none). Relation lines are skipped."""
    docs: list[Document] = []
    cur: Document | None = None
    for line in text.splitlines():
        if not line.strip():
            cur = None
            continue
        if "|t|" in line[:20]:
            pmid, _, title = line.split("|", 2)
            cur = Document(id=pmid, text=title)
            docs.append(cur)
            continue
        if "|a|" in line[:20] and cur is not None:
            cur.text += " " + line.split("|", 2)[2]
            continue
        parts = line.split("\t")
        if cur is None or len(parts) < 6 or parts[1] == "CID":
            continue
        kind = {"Chemical": "chemical", "Disease": "disease"}.get(parts[4])
        ids = [f"MESH:{i}" for i in parts[5].split("|") if i and i != "-1"]
        if kind and ids:
            cur.mentions.append(GoldMention(parts[3], kind, ids, int(parts[1]), int(parts[2])))
    return docs


async def load_bc5cdr(client: httpx.AsyncClient, split: str = "test") -> list[Document]:
    name = BC5CDR_SPLITS[split]
    url = BC5CDR_URL.format(split=name)
    return parse_pubtator(await _download(client, url, cache_dir() / "bc5cdr" / f"CDR_{name}Set.PubTator.txt"))


# ------------------------------------------------------------------ CRAFT
def _curie(iri: str) -> str | None:
    """http://purl.obolibrary.org/obo/CL_0000235 -> CL:0000235; CRAFT's own extension classes -> None."""
    m = re.search(r"/obo/([A-Za-z]+)_([0-9A-Za-z]+)$", iri)
    if m:
        return f"{m.group(1)}:{m.group(2)}"
    if re.fullmatch(r"[A-Za-z]+:\d+", iri):
        return iri
    return None


def parse_knowtator2(xml: str, kind: str) -> list[GoldMention]:
    out = []
    for ann in ET.fromstring(xml).iter("annotation"):
        cls, spans = ann.find("class"), ann.findall("span")
        curie = _curie(cls.get("id", "")) if cls is not None else None
        if curie and spans:
            text = " ".join((s.text or "") for s in spans).strip()
            out.append(GoldMention(text, kind, [curie], int(spans[0].get("start", 0)), int(spans[-1].get("end", 0))))
    return out


def parse_knowtator(xml: str, kind: str) -> list[GoldMention]:
    """The older Knowtator format: an annotation names a mention, and a classMention gives its class."""
    root = ET.fromstring(xml)
    classes = {}
    for cm in root.iter("classMention"):
        mc = cm.find("mentionClass")
        if mc is not None:
            classes[cm.get("id")] = mc.get("id", "")
    out = []
    for ann in root.iter("annotation"):
        mention, spans, text = ann.find("mention"), ann.findall("span"), ann.findtext("spannedText") or ""
        curie = _curie(classes.get(mention.get("id") if mention is not None else "", ""))
        if curie and spans:
            text = text.replace(" ... ", " ").strip()
            out.append(GoldMention(text, kind, [curie], int(spans[0].get("start", 0)), int(spans[-1].get("end", 0))))
    return out


async def load_craft(
    client: httpx.AsyncClient, split: str = "test", docs: int = 5, ontologies: list[str] | None = None
) -> list[Document]:
    root = cache_dir() / "craft" / CRAFT_VERSION
    ids_file = f"articles/ids/craft-ids-{split}.txt"
    ids = [i.strip() for i in (await _download(client, CRAFT_URL + ids_file, root / ids_file)).split() if i.strip()]
    chosen = [o for o in (ontologies or list(CRAFT_ONTOLOGIES)) if o in CRAFT_ONTOLOGIES]
    out = []
    for doc_id in ids[:docs]:
        text = await _download(client, CRAFT_URL + f"articles/txt/{doc_id}.txt", root / f"articles/txt/{doc_id}.txt")
        doc = Document(id=doc_id, text=text)
        for o in chosen:
            kind, folder, pattern, fmt = CRAFT_ONTOLOGIES[o]
            rel = f"{folder}/{pattern.format(id=doc_id)}"
            xml = await _download(client, CRAFT_URL + rel, root / rel)
            doc.mentions += (parse_knowtator2 if fmt == "knowtator2" else parse_knowtator)(xml, kind)
        out.append(doc)
    return out


# ------------------------------------------------------------------ scoring
def _norm(curie: str) -> str:
    p, _, local = curie.partition(":")
    return f"{p.upper()}:{local}"


async def _equivalents(
    engine: Any, cand: Any, target_prefix: str, cache: dict[str, set[str]], lost: dict[str, str]
) -> set[str]:
    """The candidate's ID and its cross-references, looked up once per ID when the experts used another
    ontology (BC5CDR's MeSH): MONDO and others through their xrefs, ChEBI through MyChem. A lookup that fails
    is put in `lost`: it counts as no match, not as a crash."""
    out = {_norm(cand.curie), *(_norm(x) for x in cand.xrefs if ":" in x)}
    if any(x.startswith(target_prefix + ":") for x in out):
        return out
    if cand.curie not in cache:
        more: set[str] = set()
        try:
            detail = await engine.resolve(cand.curie)
            more |= {_norm(x) for x in (detail.xrefs if detail else []) if ":" in x}
        except Exception as exc:
            lost[cand.curie] = type(exc).__name__
        if target_prefix == "MESH" and cand.curie.upper().startswith("CHEBI:"):
            mychem = engine.sources.adapter("mychem")
            if mychem is not None:
                try:
                    more |= {f"MESH:{m}" for m in await mychem.mesh_for_chebi(cand.curie)}
                except Exception as exc:
                    lost[cand.curie] = type(exc).__name__
        cache[cand.curie] = more
    return out | cache[cand.curie]


async def normalize(engine: Any, documents: list[Document], mentions: int = 200, concurrency: int = 4) -> dict:
    """Ground each distinct expert-annotated phrase and compare the top candidates with the experts' IDs."""
    seen, items = set(), []
    per_kind_cap = max(1, mentions // max(1, len({m.kind for d in documents for m in d.mentions})))
    taken: Counter[str] = Counter()
    for d in documents:
        for m in d.mentions:
            key = (m.text.lower(), m.kind, tuple(sorted(m.ids)))
            if key in seen or taken[m.kind] >= per_kind_cap:
                continue
            seen.add(key)
            taken[m.kind] += 1
            items.append(m)
    sem = asyncio.Semaphore(concurrency)
    xrefs: dict[str, set[str]] = {}
    lost: dict[str, str] = {}

    async def one(m: GoldMention) -> dict:
        gold = {_norm(i) for i in m.ids}
        prefix = next(iter(gold)).split(":")[0]
        async with sem:
            try:
                [g] = await engine.ground([Mention(text=m.text, kind=m.kind, query=m.text)])
            except Exception as exc:
                return {"text": m.text, "kind": m.kind, "gold": sorted(gold), "error": type(exc).__name__}
            hits = []
            for c in g.candidates[:5]:
                hits.append(bool(gold & await _equivalents(engine, c, prefix, xrefs, lost)))
        top = g.candidates[0] if g.candidates else None
        right = bool(hits and hits[0])
        # A lookup that did not answer, and the right ID not first: the service's miss, not the ranking's.
        failed = list(g.warnings)
        if top and top.curie in lost:
            failed.append(f"cross-references of {top.curie}: {lost[top.curie]}")
        return {
            "text": m.text,
            "kind": m.kind,
            "gold": sorted(gold),
            "top": top.curie if top else None,
            "top_label": top.label if top else None,
            "at1": right,
            "at5": any(hits),
            **({"error": failed[0]} if failed and not right else {}),
        }

    rows = await asyncio.gather(*(one(m) for m in items))
    by_kind: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        k = by_kind[r["kind"]]
        k["n"] += 1
        k["at1"] += r.get("at1", False)
        k["at5"] += r.get("at5", False)
        k["errors"] += "error" in r
    n = len(rows) or 1
    return {
        "mode": "normalize",
        "phrases": len(rows),
        "accuracy_at_1": round(sum(r.get("at1", False) for r in rows) / n, 3),
        "accuracy_at_5": round(sum(r.get("at5", False) for r in rows) / n, 3),
        "lookup_errors": sum("error" in r for r in rows),
        "by_kind": {
            k: {
                "phrases": c["n"],
                "accuracy_at_1": round(c["at1"] / c["n"], 3),
                "accuracy_at_5": round(c["at5"] / c["n"], 3),
            }
            for k, c in sorted(by_kind.items())
        },
        "misses": [r for r in rows if not r.get("at1")][:15],
    }


async def full(engine: Any, documents: list[Document], max_chars: int = 20000) -> dict:
    """Analyse each document with the server's model and compare document-level ID sets with the experts'."""
    tp = fp = fn = 0
    per_doc = []
    picks: list[dict] = []  # every comparable term chosen, with its confidence and whether the experts had it
    for d in documents:
        text = d.text[:max_chars]
        gold = {_norm(i) for m in d.mentions if m.end <= max_chars for i in m.ids}
        kinds = {m.kind for m in d.mentions}
        prefixes = {g.split(":")[0] for g in gold}
        res = await engine.analyze(text, light=True, save=False)
        found: set[str] = set()
        extra: set[str] = set()
        for a in res.annotations:
            if not a.curie or a.kind not in kinds:
                continue
            ids = {_norm(a.curie), *(_norm(x) for x in a.xrefs if ":" in x)}
            ids |= {f"MESH:{c}" for c in a.codes.get("MeSH", [])}
            match = ids & gold
            comparable = bool(match) or any(i.split(":")[0] in prefixes for i in ids)
            if match:
                found |= match
            elif comparable:
                extra.add(a.curie)  # comparable but not what the experts annotated
            picks.append(
                {
                    "curie": a.curie,
                    "confidence": a.confidence if a.model_confidence is None else a.model_confidence,
                    "confidence_after_check": a.confidence,
                    "text_support": a.text_support,
                    "backward_check": a.backward_check,
                    "judged": "right" if match else "wrong" if comparable else None,
                }
            )
        d_tp, d_fp, d_fn = len(found), len(extra), len(gold - found)
        tp, fp, fn = tp + d_tp, fp + d_fp, fn + d_fn
        per_doc.append({"document": d.id, "expected": len(gold), "found": d_tp, "extra": d_fp, "missed": d_fn})
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return {
        "mode": "full",
        "documents": len(documents),
        "precision": round(p, 3),
        "recall": round(r, 3),
        "f1": round(2 * p * r / (p + r), 3) if p + r else 0.0,
        "confidence": confidence_report(picks, float(engine.store.config.get("review_threshold", 0.6))),
        "per_document": per_doc,
        "note": "Document-level ID sets. 'extra' counts only IDs in the experts' ontologies that they did not "
        "annotate; the experts annotated a fixed set of ontologies, so other findings are not counted. "
        "confidence: whether the model's confidence told the terms the experts had (right) from comparable "
        "terms they did not (wrong); see 'reading'.",
    }


async def run_benchmark(
    engine: Any,
    corpus: str,
    mode: str = "normalize",
    split: str = "test",
    docs: int = 5,
    mentions: int = 200,
    ontologies: list[str] | None = None,
    max_chars: int = 20000,
) -> dict:
    if corpus not in CORPORA:
        raise ValueError(f"unknown corpus '{corpus}'; choose from {', '.join(CORPORA)}")
    if mode not in ("normalize", "full"):
        raise ValueError("mode is normalize or full")
    async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=15)) as client:
        if corpus == "bc5cdr":
            documents = await load_bc5cdr(client, split)
        else:
            documents = await load_craft(client, split, docs, ontologies)
    if mode == "full":
        if engine.brain is None:
            raise ValueError("full mode needs a server-side model (BIOGROUNDER_BRAIN); use mode normalize")
        report = await full(engine, documents[:docs], max_chars)
    else:
        report = await normalize(engine, documents, mentions)
    source = {
        "bc5cdr": "BioCreative V CDR corpus (NCBI, public domain); experts' IDs are MeSH",
        "craft": f"CRAFT {CRAFT_VERSION} (CC BY 3.0); experts' IDs are OBO ontology classes",
    }[corpus]
    return {"corpus": corpus, "split": split, "source": source, "documents_read": len(documents), **report}
