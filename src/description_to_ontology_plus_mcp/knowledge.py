"""The editable learning store.

Everything the service "learns" is a plain file a person can open, read, edit, diff and send
as a pull request:

    knowledge/
      config.yaml        which ontologies to search per entity kind, review threshold, ...
      guidelines.yaml    plain-language curation rules
      dictionary.yaml    the learning dictionary: phrase -> ID, confirmed / learned / rejected
      examples/*.yaml    worked examples (input text + what a good answer looks like)
      runs/*.json        saved analyses (local, not committed)
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .models import AnalysisResult, DictionaryEntry, Example, Guideline
from .textsim import TfidfIndex, jaccard, normalize

DEFAULT_CONFIG: dict = {
    "kind_ontologies": {
        "disease": ["mondo", "doid"],
        "phenotype": ["hp", "mp"],
        "biological_process": ["go"],
        "molecular_function": ["go"],
        "cellular_component": ["go"],
        "pathway": ["go"],
        "anatomy": ["uberon"],
        "cell_type": ["cl"],
        "chemical": ["chebi"],
        "gene": ["ncbigene"],
        "organism": ["ncbitaxon"],
        "assay": ["bao", "obi"],
        "other": ["mondo", "go", "hp", "uberon", "chebi"],
    },
    "crosswalk": {"mondo": ["DOID"], "doid": ["MONDO"]},
    "review_threshold": 0.6,
    "examples_per_request": 3,
    "candidates_per_mention": 8,
    "gene_species": "human,mouse",
    "learning": {"auto_learn": True, "min_confidence": 0.85},
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60] or uuid.uuid4().hex[:8]


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _dump_yaml(data) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)


class KnowledgeStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.examples_dir = self.root / "examples"
        self.runs_dir = self.root / "runs"
        self._lock = threading.RLock()
        self._index: TfidfIndex | None = None
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ config
    @property
    def config(self) -> dict:
        path = self.root / "config.yaml"
        cfg = dict(DEFAULT_CONFIG)
        if path.exists():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for k, v in loaded.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k] = {**cfg[k], **v}
                else:
                    cfg[k] = v
        return cfg

    def ontologies_for(self, kind: str) -> list[str]:
        table = self.config["kind_ontologies"]
        return list(table.get(kind) or table.get("other") or [])

    # ------------------------------------------------------------ outside sources (sources.yaml)
    def list_sources_raw(self) -> list[dict]:
        path = self.root / "sources.yaml"
        if not path.exists():
            return []
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return [s for s in data.get("sources") or [] if isinstance(s, dict) and s.get("id")]

    def update_source(self, source_id: str, changes: dict) -> dict | None:
        """Edit one catalogue entry in place, keeping the file's header comments."""
        path = self.root / "sources.yaml"
        with self._lock:
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            m = re.search(r"^sources:", text, flags=re.M)
            header = text[: m.start()] if m else ""
            items = self.list_sources_raw()
            target = next((s for s in items if s["id"] == source_id), None)
            if target is None:
                return None
            target.update({k: v for k, v in changes.items() if v is not None})
            _atomic_write(path, header + _dump_yaml({"sources": items}))
            return target

    # ------------------------------------------------------------ examples
    def list_examples(self) -> list[Example]:
        out = []
        if self.examples_dir.exists():
            for p in sorted(self.examples_dir.glob("*.yaml")):
                data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                data.setdefault("id", p.stem)
                out.append(Example.model_validate(data))
        return out

    def get_example(self, example_id: str) -> Example | None:
        p = self.examples_dir / f"{slugify(example_id)}.yaml"
        if not p.exists():
            return None
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        data.setdefault("id", p.stem)
        return Example.model_validate(data)

    def save_example(self, example: Example) -> Example:
        with self._lock:
            example.id = slugify(example.id or example.title)
            data = example.model_dump(exclude_defaults=False)
            _atomic_write(self.examples_dir / f"{example.id}.yaml", _dump_yaml(data))
            self._index = None
            return example

    def new_example_id(self, title: str) -> str:
        base = slugify(title)
        candidate, n = base, 2
        while (self.examples_dir / f"{candidate}.yaml").exists():
            candidate, n = f"{base}-{n}", n + 1
        return candidate

    def delete_example(self, example_id: str) -> bool:
        with self._lock:
            p = self.examples_dir / f"{slugify(example_id)}.yaml"
            if p.exists():
                p.unlink()
                self._index = None
                return True
            return False

    def similar_examples(self, text: str, k: int | None = None, exclude: set[str] | None = None) -> list[Example]:
        k = self.config["examples_per_request"] if k is None else k
        examples = {e.id: e for e in self.list_examples()}
        if not examples or k <= 0:
            return []
        if self._index is None or set(self._index.ids) != set(examples):
            self._index = TfidfIndex({i: f"{e.title}\n{e.text}" for i, e in examples.items()})
        picked = [i for i, _ in self._index.query(text, k=k, exclude=exclude)]
        # Pad with other examples so the brain always sees the expected style and depth.
        for i in examples:
            if len(picked) >= k:
                break
            if i not in picked and not (exclude and i in exclude):
                picked.append(i)
        return [examples[i] for i in picked]

    # ------------------------------------------------------------ guidelines
    def list_guidelines(self) -> list[Guideline]:
        p = self.root / "guidelines.yaml"
        if not p.exists():
            return []
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        return [Guideline.model_validate(g) for g in data.get("guidelines", [])]

    def _write_guidelines(self, items: list[Guideline]) -> None:
        _atomic_write(
            self.root / "guidelines.yaml",
            "# Plain-language curation rules. Edit freely; the brain reads all of them.\n"
            + _dump_yaml({"guidelines": [g.model_dump() for g in items]}),
        )

    def add_guideline(self, text: str, kinds: list[str] | None = None) -> Guideline:
        with self._lock:
            items = self.list_guidelines()
            existing = {g.id for g in items}
            gid, n = slugify(text)[:40], 2
            base = gid
            while gid in existing:
                gid, n = f"{base}-{n}", n + 1
            g = Guideline(id=gid, text=text.strip(), kinds=kinds or [])
            items.append(g)
            self._write_guidelines(items)
            return g

    def remove_guideline(self, guideline_id: str) -> bool:
        with self._lock:
            items = self.list_guidelines()
            kept = [g for g in items if g.id != guideline_id]
            if len(kept) == len(items):
                return False
            self._write_guidelines(kept)
            return True

    def guidelines_for(self, kinds: set[str] | None = None) -> list[Guideline]:
        return [g for g in self.list_guidelines() if not g.kinds or not kinds or set(g.kinds) & kinds]

    # ------------------------------------------------------------ the learning dictionary
    def list_dictionary(self, status: str | None = None) -> list[DictionaryEntry]:
        p = self.root / "dictionary.yaml"
        if not p.exists():
            return []
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        items = [DictionaryEntry.model_validate(d) for d in data.get("entries") or []]
        return [e for e in items if not status or e.status == status]

    def _write_dictionary(self, items: list[DictionaryEntry]) -> None:
        items = sorted(items, key=lambda e: (normalize(e.phrase), e.curie))
        _atomic_write(
            self.root / "dictionary.yaml",
            "# The learning dictionary: phrase -> ontology ID, grown by using the MCP.\n"
            "#   confirmed = a person said so (strong prior)\n"
            "#   learned   = picked up automatically from confident analyses or added by an AI\n"
            "#               (weak prior that grows with `count`, until a person confirms or rejects it)\n"
            "#   rejected  = a person said this phrase does NOT mean this ID\n"
            "# Edit, confirm, reject or delete entries freely. Terms themselves always come live from OLS.\n"
            + _dump_yaml({"entries": [e.model_dump() for e in items]}),
        )

    def upsert_entry(
        self,
        phrase: str,
        curie: str,
        status: str,
        source: str = "curator",
        kind: str | None = None,
        label: str = "",
        note: str = "",
    ) -> tuple[DictionaryEntry, bool]:
        """Add or update an entry. Returns (entry, changed).

        A person's verdict (confirmed / rejected) always overrides; automatic learning only adds
        new 'learned' entries or reinforces existing ones, and never touches a rejected entry.
        """
        with self._lock:
            items = self.list_dictionary()
            key = normalize(phrase)
            for e in items:
                if normalize(e.phrase) != key or e.curie != curie:
                    continue
                if status == "learned":
                    if e.status == "rejected":
                        return e, False
                    e.count += 1  # reinforcement, also for confirmed entries
                elif e.status == status:
                    e.count += 1
                else:  # a person changed the verdict: latest wins
                    e.status, e.count = status, 1
                if source == "curator":
                    e.source = "curator"
                e.note = note or e.note
                e.label = label or e.label
                e.kind = kind or e.kind
                e.updated = now()
                self._write_dictionary(items)
                return e, True
            e = DictionaryEntry(
                phrase=phrase.strip(), curie=curie, status=status, source=source,
                kind=kind, label=label, note=note, updated=now(),
            )
            items.append(e)
            self._write_dictionary(items)
            return e, True

    def remove_entry(self, phrase: str, curie: str) -> bool:
        with self._lock:
            items = self.list_dictionary()
            key = normalize(phrase)
            kept = [e for e in items if not (normalize(e.phrase) == key and e.curie == curie)]
            if len(kept) == len(items):
                return False
            self._write_dictionary(kept)
            return True

    def entries_for_phrase(self, phrase: str, kind: str | None = None) -> list[DictionaryEntry]:
        """Entries for the same or a near-identical phrase (same words, or >= 75% token overlap)."""
        key = normalize(phrase)
        out = []
        for e in self.list_dictionary():
            if kind and e.kind and e.kind != kind:
                continue
            ek = normalize(e.phrase)
            if ek == key or jaccard(ek, key) >= 0.75:
                out.append(e)
        return out

    def entries_in_text(self, text: str, limit: int = 40) -> list[DictionaryEntry]:
        body = f" {normalize(text)} "
        hits = [e for e in self.list_dictionary() if f" {normalize(e.phrase)} " in body]
        order = {"confirmed": 0, "rejected": 1, "learned": 2}
        hits.sort(key=lambda e: (order[e.status], -e.count))
        return hits[:limit]

    # ------------------------------------------------------------ runs
    def new_run_id(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]

    def save_run(self, result: AnalysisResult) -> None:
        _atomic_write(self.runs_dir / f"{result.run_id}.json", result.model_dump_json(indent=2))

    def get_run(self, run_id: str) -> AnalysisResult | None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id or ""):
            return None
        p = self.runs_dir / f"{run_id}.json"
        if not p.exists():
            return None
        return AnalysisResult.model_validate(json.loads(p.read_text(encoding="utf-8")))

    def list_runs(self, status: str | None = None, limit: int = 50) -> list[dict]:
        if not self.runs_dir.exists():
            return []
        out = []
        for p in sorted(self.runs_dir.glob("*.json"), reverse=True):
            try:
                r = AnalysisResult.model_validate(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                continue
            if status and r.status != status:
                continue
            out.append(
                {
                    "run_id": r.run_id,
                    "created": r.created,
                    "status": r.status,
                    "summary": r.summary,
                    "text_preview": r.text[:160],
                    "review_reasons": r.review_reasons,
                }
            )
            if len(out) >= limit:
                break
        return out
