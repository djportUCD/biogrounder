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

import contextlib
import copy
import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .models import AnalysisResult, DictionaryEntry, Example, Guideline
from .textsim import TfidfIndex, normalize, tokens
from .validation import needs_a_person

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
        "cell_line": ["cellosaurus", "clo"],
        "chemical": ["chebi"],
        "gene": ["ncbigene"],
        "organism": ["ncbitaxon"],
        "assay": ["bao", "obi"],
        "medical_action": ["maxo"],
        "genotype": ["geno"],
        "chromosome": ["chr"],
        "other": ["mondo", "go", "hp", "uberon", "chebi"],
    },
    "crosswalk": {"mondo": ["DOID"], "doid": ["MONDO"]},
    "review_threshold": 0.6,
    "review_ungrounded": False,
    "check_unnamed_terms": True,
    "check_timeout_seconds": 0,
    "examples_per_request": 3,
    "candidates_per_mention": 8,
    "gene_species": "human,mouse",
    "learning": {"auto_learn": True, "min_confidence": 0.85},
}


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60] or uuid.uuid4().hex[:8]


def _patiently(do: Callable[[], Any]) -> Any:
    """Windows refuses, for a moment, to open a file that is being replaced, or to replace one being read."""
    for wait in (0.02, 0.1, 0.3):
        try:
            return do()
        except PermissionError:
            time.sleep(wait)
    return do()


def _read(path: Path) -> str:
    return _patiently(lambda: path.read_text(encoding="utf-8"))


def _atomic_write(path: Path, content: str) -> None:
    """Write a file whole or not at all. The copy it is made in is this call's own: two servers on one folder
    (two AI apps) may write the same file at the same moment."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        _patiently(lambda: tmp.replace(path))
    except OSError:  # a file that cannot be replaced: leave no half-written copy beside it
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


# libyaml's C loader and dumper when installed: about ten times faster than the pure-Python ones.
_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_Dumper = getattr(yaml, "CSafeDumper", yaml.SafeDumper)


def _load_yaml(text: str):
    return yaml.load(text, Loader=_Loader)


def _dump_yaml(data) -> str:
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=100)


def holds_elsewhere(e: DictionaryEntry) -> bool:
    """May this entry say what its phrase means in another text? Not an abbreviation that no person confirmed."""
    return e.status != "learned" or not needs_a_person(e.phrase, e.kind, e.curie)


LOCK_SECONDS = 10.0  # far longer than a change takes


def _lock_file(fd: int) -> None:
    """Lock an open file for this process, or raise OSError when another has it. The system lets go of it when
    the file is closed, also when the process dies, so a lock is never left behind."""
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


class _FolderLock:
    """One change at a time to a knowledge folder, also between processes: each change reads a file, edits it
    and writes it back, and two at once would lose one. Entered again by its holder, it does nothing more. When
    the folder cannot be locked, the change is tried all the same."""

    def __init__(self, root: Path):
        self.path = root / ".lock"
        self._thread = threading.RLock()
        self._depth = 0
        self._fd: int | None = None

    def __enter__(self) -> None:
        self._thread.acquire()
        self._depth += 1
        if self._depth > 1:
            return
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR)
        except OSError:  # no such folder yet, or one that cannot be written
            return
        end = time.monotonic() + LOCK_SECONDS
        while self._fd is None:
            try:
                _lock_file(fd)
                self._fd = fd
            except OSError:
                if time.monotonic() > end:
                    os.close(fd)
                    return
                time.sleep(0.005)

    def __exit__(self, *exc) -> None:
        self._depth -= 1
        if not self._depth and self._fd is not None:
            os.close(self._fd)
            self._fd = None
        self._thread.release()


class _Dictionary:
    """The dictionary's entries, and which of them share a word with a phrase: comparing a phrase with every
    entry, for every concept of a text, was half the computing of an analysis."""

    def __init__(self, entries: list[DictionaryEntry]):
        self.rows = [(normalize(e.phrase), e) for e in entries]
        self._words = [frozenset(tokens(key)) for key, _ in self.rows]
        self._by_key: dict[str, list[int]] = {}
        self._by_word: dict[str, list[int]] = {}
        for n, (key, _) in enumerate(self.rows):
            self._by_key.setdefault(key, []).append(n)
            for w in self._words[n]:
                self._by_word.setdefault(w, []).append(n)

    def near(self, key: str, overlap: float) -> list[DictionaryEntry]:
        """The entries written the same, or sharing at least this part of their words, in the file's order."""
        words = frozenset(tokens(key))
        found = set(self._by_key.get(key, ()))
        for n in {n for w in words for n in self._by_word.get(w, ())}:
            theirs = self._words[n]
            if len(words & theirs) >= overlap * len(words | theirs):
                found.add(n)
        return [self.rows[n][1] for n in sorted(found)]


class KnowledgeStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.examples_dir = self.root / "examples"
        self.runs_dir = self.root / "runs"
        self._lock = _FolderLock(self.root)
        self._index: TfidfIndex | None = None
        self._index_sig: tuple = ()
        self._examples_sig: tuple = ()
        self._files: dict[Path, tuple] = {}  # path -> (file signature, parsed value)
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ file cache
    def _cached(self, path: Path, build):
        """The parsed file, re-read only when it changes on disk (so hand edits are still picked up).
        Callers must not modify what they get back."""
        try:
            st = _patiently(path.stat)
            sig = (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            sig = None
        hit = self._files.get(path)
        if hit is not None and hit[0] == sig:
            return hit[1]
        value = build(sig is not None)
        self._files[path] = (sig, value)
        return value

    def _write(self, path: Path, content: str) -> None:
        _atomic_write(path, content)
        self._files.pop(path, None)

    # ------------------------------------------------------------ config
    @property
    def config(self) -> dict:
        return self._cached(self.root / "config.yaml", self._read_config)

    def _read_config(self, exists: bool) -> dict:
        path = self.root / "config.yaml"
        cfg = dict(DEFAULT_CONFIG)
        if exists:
            from . import seeding

            # A folder that follows releases takes the settings a newer release added (see seeding.py).
            loaded = seeding.settings_for(self.root, _load_yaml(_read(path)) or {})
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
        """The catalogue entries (cached until sources.yaml changes; do not modify them)."""
        path = self.root / "sources.yaml"

        def entries(p: Path) -> list[dict]:
            data = (_load_yaml(_read(p)) or {}) if p.exists() else {}
            return [s for s in data.get("sources") or [] if isinstance(s, dict) and s.get("id")]

        def read(exists: bool) -> list[dict]:
            return self._with_newer_sources(entries(path) if exists else [], entries)

        return self._cached(path, read)

    def _with_newer_sources(self, have: list[dict], entries) -> list[dict]:
        """A folder made by an earlier release keeps its own sources.yaml, so a source a later release adds
        (Cellosaurus, for cell lines) would never reach it. Such a source is taken from the installed package:
        one that is in the package's catalogue, not in this folder's, and not among those the folder started
        from, so a source the person removed stays removed. Only a folder that follows releases gets this
        (see seeding.py); a checkout or a folder of the person's own making is left as it is."""
        from . import seeding

        release = seeding.release_folder(self.root) if have and seeding.follows(self.root) else None
        if release is None or not (packaged := release / "sources.yaml").exists():
            return have
        known = {s["id"] for s in have} | seeding.started_from(self.root)["sources"]
        return have + [s for s in entries(packaged) if s["id"] not in known]

    def update_source(self, source_id: str, changes: dict) -> dict | None:
        """Edit one catalogue entry in place, keeping the file's header comments."""
        path = self.root / "sources.yaml"
        with self._lock:
            text = _read(path) if path.exists() else ""
            m = re.search(r"^sources:", text, flags=re.M)
            header = text[: m.start()] if m else ""
            items = copy.deepcopy(self.list_sources_raw())
            target = next((s for s in items if s["id"] == source_id), None)
            if target is None:
                return None
            target.update({k: v for k, v in changes.items() if v is not None})
            self._write(path, header + _dump_yaml({"sources": items}))
            return target

    # ------------------------------------------------------------ examples
    def _read_example(self, p: Path) -> Example | None:
        def read(exists: bool) -> Example | None:
            if not exists:
                return None
            data = _load_yaml(_read(p)) or {}
            data.setdefault("id", p.stem)
            return Example.model_validate(data)

        return self._cached(p, read)

    def list_examples(self) -> list[Example]:
        paths = sorted(self.examples_dir.glob("*.yaml")) if self.examples_dir.exists() else []
        out = [e for e in (self._read_example(p) for p in paths) if e is not None]
        self._examples_sig = tuple((p.name, self._files.get(p, (None,))[0]) for p in paths)
        return out

    def get_example(self, example_id: str) -> Example | None:
        return self._read_example(self.examples_dir / f"{slugify(example_id)}.yaml")

    def save_example(self, example: Example) -> Example:
        with self._lock:
            example.id = slugify(example.id or example.title)
            data = example.model_dump(exclude_defaults=False)
            self._write(self.examples_dir / f"{example.id}.yaml", _dump_yaml(data))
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
        if self._index is None or self._index_sig != self._examples_sig:  # rebuilt when any example changes
            self._index = TfidfIndex({i: f"{e.title}\n{e.text}" for i, e in examples.items()})
            self._index_sig = self._examples_sig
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

        def read(exists: bool) -> list[Guideline]:
            data = (_load_yaml(_read(p)) or {}) if exists else {}
            return [Guideline.model_validate(g) for g in data.get("guidelines", [])]

        return list(self._cached(p, read))

    def _write_guidelines(self, items: list[Guideline]) -> None:
        self._write(
            self.root / "guidelines.yaml",
            "# Plain-language curation rules. Edit freely; the brain reads all of them.\n"
            + _dump_yaml({"guidelines": [g.model_dump() for g in items]}),
        )

    def append_guidelines(self, items: list[Guideline]) -> None:
        """Add rules at the end of guidelines.yaml. The file's own text (its comments, its wording) is kept
        when the rules can simply be appended; otherwise the file is rewritten."""
        with self._lock:
            path = self.root / "guidelines.yaml"
            have = self.list_guidelines()  # read again here: a rule that is already there is not added twice
            ids, texts = {g.id for g in have}, {normalize(g.text) for g in have}
            items = [g for g in items if g.id not in ids and normalize(g.text) not in texts]
            if not items:
                return
            text = _read(path) if path.exists() else ""
            appended = text.rstrip("\n") + "\n" + _dump_yaml([g.model_dump() for g in items])
            try:  # appending keeps the file's own text, but only if the result still reads as the same rules
                rules = (_load_yaml(appended) or {}).get("guidelines")
                same = [g.get("id") for g in rules] == [g.id for g in [*have, *items]]
            except Exception:
                same = False
            if same:
                self._write(path, appended)
            else:
                self._write_guidelines([*have, *items])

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
    def _dictionary(self) -> _Dictionary:
        """The entries, cached until dictionary.yaml changes."""
        p = self.root / "dictionary.yaml"

        def read(exists: bool) -> _Dictionary:
            data = (_load_yaml(_read(p)) or {}) if exists else {}
            return _Dictionary([DictionaryEntry.model_validate(d) for d in data.get("entries") or []])

        return self._cached(p, read)

    def list_dictionary(self, status: str | None = None) -> list[DictionaryEntry]:
        return [e for _, e in self._dictionary().rows if not status or e.status == status]

    def _write_dictionary(self, items: list[DictionaryEntry]) -> None:
        items = sorted(items, key=lambda e: (normalize(e.phrase), e.curie))
        self._write(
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
        return self.upsert_entries(
            [
                {
                    "phrase": phrase,
                    "curie": curie,
                    "status": status,
                    "source": source,
                    "kind": kind,
                    "label": label,
                    "note": note,
                }
            ]
        )[0]

    def upsert_entries(self, rows: list[dict]) -> list[tuple[DictionaryEntry, bool]]:
        """upsert_entry for several entries, with one write of the file."""
        with self._lock:
            rows_now = self._dictionary().rows
            items = [e.model_copy() for _, e in rows_now]  # never edit the cached ones
            known: dict[tuple[str, str], DictionaryEntry] = {}
            for (key, _), e in zip(rows_now, items, strict=True):
                known.setdefault((key, e.curie), e)
            out, changed_any = [], False
            for row in rows:
                res = self._upsert(items, known, **row)
                changed_any = changed_any or res[1]
                out.append(res)
            if changed_any:
                self._write_dictionary(items)
            return out

    @staticmethod
    def _upsert(
        items: list[DictionaryEntry],
        known: dict[tuple[str, str], DictionaryEntry],
        phrase: str,
        curie: str,
        status: str,
        source: str = "curator",
        kind: str | None = None,
        label: str = "",
        note: str = "",
    ) -> tuple[DictionaryEntry, bool]:
        key = (normalize(phrase), curie)
        if (e := known.get(key)) is not None:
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
            return e, True
        e = DictionaryEntry(
            phrase=phrase.strip(),
            curie=curie,
            status=status,
            source=source,
            kind=kind,
            label=label,
            note=note,
            updated=now(),
        )
        items.append(e)
        known[key] = e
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
        near = self._dictionary().near(normalize(phrase), 0.75)
        return [e for e in near if not (kind and e.kind and e.kind != kind)]

    def entries_in_text(self, text: str, limit: int = 40) -> list[DictionaryEntry]:
        body = f" {normalize(text)} "
        hits = [e for ek, e in self._dictionary().rows if f" {ek} " in body]
        order = {"confirmed": 0, "rejected": 1, "learned": 2}
        hits.sort(key=lambda e: (order[e.status], -e.count))
        return hits[:limit]

    # ------------------------------------------------------------ what a run was made with
    def fingerprint(self) -> dict[str, str]:
        """A fingerprint of each part of the knowledge as it is used: its content, so not its comments or layout.
        Of the dictionary, only what a person decided: nearly every run adds learned entries or raises their
        counts, and the fingerprint would then differ from one run to the next."""

        def plain(value):  # YAML allows keys that are not strings (2024:, no:), which cannot be sorted with them
            if isinstance(value, dict):
                return {str(k): plain(v) for k, v in value.items()}
            return [plain(v) for v in value] if isinstance(value, (list, tuple)) else value

        def of(value) -> str:
            said = json.dumps(plain(value), sort_keys=True, ensure_ascii=False, default=str)
            return hashlib.sha256(said.encode()).hexdigest()[:16]

        decided = [e.model_dump(include={"phrase", "curie", "status", "kind", "note"}) for e in self.list_dictionary()]
        return {
            "config": of(self.config),
            "sources": of(self.list_sources_raw()),
            "guidelines": of([g.model_dump() for g in self.list_guidelines()]),
            "examples": of([e.model_dump() for e in self.list_examples()]),
            "dictionary": of([e for e in decided if e["status"] != "learned"]),
        }

    # ------------------------------------------------------------ runs
    def new_run_id(self) -> str:
        return datetime.now(UTC).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]

    def save_run(self, result: AnalysisResult) -> None:
        self._write(self.runs_dir / f"{result.run_id}.json", result.model_dump_json(indent=2))

    def get_run(self, run_id: str) -> AnalysisResult | None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id or ""):
            return None
        p = self.runs_dir / f"{run_id}.json"
        if not p.exists():
            return None
        return AnalysisResult.model_validate(json.loads(_read(p)))

    def runs_to_retry(self) -> list[str]:
        """The saved runs with a lookup that got no answer and that a retry can redo, and those marked `auto`
        that hold possibly missed terms (saved before those were a review reason), oldest first."""
        out = []
        missed = bool(self.config.get("review_possibly_missed", True))  # off: they are only listed
        for p in sorted(self.runs_dir.glob("*.json")) if self.runs_dir.exists() else []:
            try:
                r = json.loads(_read(p))
            except Exception:
                continue
            if not isinstance(r, dict):
                continue
            if any(f.get("redo") == "retry" for f in r.get("failed_lookups") or []) or (
                missed and r.get("status") == "auto" and r.get("possibly_missed")
            ):
                out.append(r.get("run_id") or p.stem)
        return out

    def list_runs(self, status: str | None = None, limit: int = 50) -> list[dict]:
        if not self.runs_dir.exists():
            return []
        out = []
        for p in sorted(self.runs_dir.glob("*.json"), reverse=True):
            try:  # read the few fields listed, without validating the whole run
                r = json.loads(_read(p))
                if not isinstance(r, dict) or not r.get("run_id"):
                    continue
            except Exception:
                continue
            if status and r.get("status") != status:
                continue
            out.append(
                {
                    "run_id": r["run_id"],
                    "created": r.get("created", ""),
                    "status": r.get("status", ""),
                    "summary": r.get("summary", ""),
                    "text_preview": str(r.get("text", ""))[:160],
                    "review_reasons": r.get("review_reasons", []),
                    **({"awaiting_check": r["awaiting_check"]} if r.get("awaiting_check") else {}),
                }
            )
            if len(out) >= limit:
                break
        return out
