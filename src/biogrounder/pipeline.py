"""Orchestration: read -> retrieve -> choose -> validate -> crosswalk -> save. Plus the refine loop."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import re
import time
from collections.abc import Collection, Iterable
from pathlib import Path
from typing import ClassVar

from . import __version__, record, seeding
from .brain import Brain, BrainError, BrainTimeout, make_brain
from .config import Settings
from .genes import GeneClient
from .grounding import NAMED as NAME_MATCH
from .grounding import NO_SHORTER, Grounder, offered_concept
from .identifiers import IdentifierFinder, codes_from_xrefs
from .knowledge import KnowledgeStore, holds_elsewhere, now
from .models import (
    AnalysisResult,
    Annotation,
    Candidate,
    Correction,
    Counterpart,
    Example,
    ExpectedAnnotation,
    FailedLookup,
    Grounding,
    ListedPhrase,
    Mention,
    Relation,
    SaidSource,
    SourceOrganism,
    SupportVerdict,
)
from .ols import OLSClient, ontology_for_curie
from .sources import GeneSetsAdapter, MyChemAdapter, MyDiseaseAdapter, SourceError, SourceRegistry, key_help, rs_number
from .species import (
    Concept,
    TextSpecies,
    gene_species_of,
    not_searched,
    scientific_name,
    searched_taxa,
    species_of,
    taxa_in,
    taxon_named,
)
from .textsim import named_by_end, normalize
from .validation import (
    BELOW_ANNOTATOR,
    NAMED,
    SCORING_NOTE,
    SIMILAR,
    SUPPORT_ORDER,
    across_a_list,
    in_text,
    needs_a_person,
    norm,
    score_example,
    spans_not_in,
    spans_of,
    summarize,
    text_support,
    unsupported_reason,
)


def _replacement_curie(replaced_by: str | None) -> str | None:
    """OLS gives a replacement as an IRI or 'GO_0005635'; turn it into a CURIE."""
    if not replaced_by:
        return None
    tail = replaced_by.rstrip("/").rsplit("/", 1)[-1]
    if ":" in tail:
        return tail
    return tail.replace("_", ":", 1) if "_" in tail else None


_BACKGROUND: set[asyncio.Task] = set()  # the event loop keeps only weak references to tasks


def _background(coro) -> None:
    """Start a coroutine without waiting for it; its errors are swallowed (a later call retries)."""
    task = asyncio.ensure_future(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_finished)


def _finished(task: asyncio.Task) -> None:
    _BACKGROUND.discard(task)
    if not task.cancelled():
        task.exception()  # retrieved, so it is not reported as never retrieved


class BrainUnavailable(RuntimeError):
    pass


class Engine:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or Settings()
        self.store = KnowledgeStore(self.settings.knowledge_dir)
        self.ols = OLSClient(self.settings.ols_base, self.settings.http_timeout)
        self.genes = GeneClient(self.settings.mygene_base, self.settings.http_timeout)
        self.sources = SourceRegistry(self.store, self.ols, self.genes, self.settings.http_timeout)
        self.grounder = Grounder(self.store, self.ols, self.genes, self.sources)
        self.identifiers = IdentifierFinder(self.store, self.sources, self.genes)
        self.brain: Brain | None = None
        self.brain_error: str | None = None
        self.last_record: Path | None = None  # where the record of the last run is, when one was asked for
        try:
            self.brain = make_brain(self.settings)
        except Exception as exc:  # a missing key or a bad setting must not stop the server: report it
            self.brain_error = str(exc)

    async def aclose(self) -> None:
        await asyncio.gather(
            self.ols.aclose(),
            self.genes.aclose(),
            self.sources.aclose(),
            *([self.brain.aclose()] if self.brain is not None else []),
            return_exceptions=True,
        )

    # ================================================================ analyze route
    def _no_brain(self) -> str:
        if self.brain_error:
            return f"The server-side model is not ready: {self.brain_error}"
        return (
            "No server-side model is set (BIOGROUNDER_BRAIN=anthropic, openai, gemini, ollama, ...). "
            "In 'client' mode the calling AI does the reading: call get_learning_context, then ground_terms, "
            "then record_analysis."
        )

    @contextlib.contextmanager
    def _recorded(self, run_id: str, doing: str, **start):
        """Keep a record of what is done inside, when that is asked for (Settings.record)."""
        if not self.settings.record:
            yield
            return
        rec = record.Record(self.store.runs_dir / "records" / f"{run_id}.jsonl")
        self.last_record = rec.path
        with rec.active(run_id=run_id, doing=doing, created=now(), biogrounder=__version__, **start):
            yield

    def status(self) -> dict:
        return {
            "version": __version__,
            "brain": self.settings.brain,
            "model": self.brain.model_name if self.brain else None,
            **({"brain_error": self.brain_error} if self.brain_error else {}),
            "knowledge_dir": str(self.store.root),
            "knowledge_fingerprint": self.store.fingerprint(),
            "knowledge_follows_releases": seeding.follows(self.store.root),
            **({"received_from_releases": got} if (got := seeding.received(self.store.root)) else {}),
            "examples": len(self.store.list_examples()),
            "guidelines": len(self.store.list_guidelines()),
            "dictionary": {s: len(self.store.list_dictionary(s)) for s in ("confirmed", "learned", "rejected")},
            "auto_learn": bool(self.store.config.get("learning", {}).get("auto_learn", True)),
            "routes": list(self.settings.routes),
            "ontology_service": self.settings.ols_base,
            "sources": {
                s.id: ("active" if (st := self.sources.state(s))["active"] else st["reason"])
                for s in self.sources.specs()
            },
        }

    def learning_context(self, text: str, exclude_examples: set[str] | None = None) -> dict:
        """Everything the reasoning step should see: similar examples, rules, dictionary entries."""
        examples = self.store.similar_examples(text, exclude=exclude_examples)
        return {
            "examples": [e.model_dump() for e in examples],
            "guidelines": [g.model_dump() for g in self.store.list_guidelines()],
            "dictionary": [e.model_dump() for e in self.store.entries_in_text(text) if holds_elsewhere(e)],
            "kind_ontologies": self.store.config["kind_ontologies"],
            "outside_sources": self.sources.catalogue(brief=True),
        }

    async def ground(self, mentions: list[Mention], ontologies: list[str] | None = None) -> list[Grounding]:
        return await self.grounder.ground_many(mentions, ontologies)

    # ---------------------------------------------------------------- outside sources
    def list_sources(self) -> list[dict]:
        return self.sources.catalogue()

    async def ask_source(self, source_id: str, query: str, kind: str = "other", limit: int = 5) -> dict:
        return await self.sources.ask(source_id, query, kind, limit)

    async def scan_text(self, text: str, wait_seconds: float | None = None) -> dict:
        """Run the active text annotators (BioPortal, PubTator, ...) over a whole text in the background
        and wait up to `wait_seconds` for them; if they are still going, the answer carries a scan_id."""
        text = text.strip()  # as a run stores it, so the run finds this scan's job
        if not self.sources.annotators_active():
            return await self.sources.annotate(text)  # explains which annotator needs a key
        if wait_seconds is None:
            wait_seconds = float((self.store.config.get("literature") or {}).get("scan_wait_seconds", 120))
        scan_id = self.sources.start_scan(text)
        return await self.sources.scan_result(scan_id, wait_seconds)

    async def scan_many(self, texts: list[str], wait_seconds: float = 30) -> dict:
        """Queue many texts for the slow text scan in one job, and file each text's result as a single scan
        files it.

        PubTator's text service is a queue whose wait is per job, not per text: twenty texts sent one by one
        wait twenty times, and sent together they wait once. Texts already scanned or already queued are not
        sent again (one queued on its own long ago, which nothing is waiting for, is asked for once and joins the job if it is still not ready). Once a text's result is filed, a scan or an analysis of that text finds it at once, and
        complete_run takes it into a run that went out without it. No model is asked.

        If the job is still running after wait_seconds the answer says so: ask again with the same texts."""
        texts = [t.strip() for t in texts]
        if not any(texts):
            raise ValueError("no text given")
        if len(texts) > SCAN_MANY:
            raise ValueError(f"at most {SCAN_MANY} texts in one call ({len(texts)} given)")
        found = self.sources.batch_annotator()
        if found is None:
            return {
                "status": "no annotator",
                "texts": len(texts),
                "note": "No active text annotator takes many texts in one job (pubtator_text does).",
            }
        sid, adapter = found
        again = (
            "Ask again with the same texts in a minute or two: what is queued is not queued again (PubTator "
            "often needs 1-3 minutes for a job, sometimes far longer)."
        )
        try:
            # The wait is for the answers; sending is done to its end first (see annotate_many).
            res = await adapter.annotate_many(texts, max(COLLECT_SECONDS, float(wait_seconds)))
        except SourceError as exc:
            return {"status": "failed", "annotator": sid, "texts": len(texts), "error": str(exc)}
        count = {s: sum(r["status"] == s for r in res["results"]) for s in ("done", "waiting", "failed")}
        out = {"annotator": sid, **res, **count}
        if count["failed"]:
            return {
                "status": "failed",
                **out,
                "next": f"{count['failed']} text(s) were not queued, or their job was refused or lost: see 'why' "
                "in results. Asking again sends those again; the others are kept or queued.",
            }
        if count["waiting"]:
            return {"status": "running", **out, "next": again}
        return {
            "status": "done",
            **out,
            "next": "Each text's result is kept: analyze or scan a text and it is there at once, and "
            "complete_run_from_scan(run_id) takes it into a run that went out without it.",
        }

    async def complete_run(self, run_id: str, wait_seconds: float = 30) -> dict:
        """Bring a saved run up to date with what the outside text annotators found, without asking the model.

        The slow text scan (PubTator, a queue) often answers after the analysis has gone out. Its job is
        remembered, so this collects it: the terms it found that the run chose get the support 'annotator'
        (and lose the review reason that nothing in the text supported them), the ones the run did not choose
        are listed as possibly_missed, and the run's status follows its review reasons. The reading, the chosen
        IDs, their confidence and the backward check stay as they were. Nothing is learned from it, except from a
        term that waited for its second check and that the scan found.

        If the scan is still running after wait_seconds, the run is left untouched and the answer says so:
        ask again a little later. Asking twice changes nothing more."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"no run '{run_id}'")
        with self._recorded(run_id, "complete"):
            start = time.perf_counter()
            out = await self._complete_run(run, run_id, wait_seconds)
            record.write("text_scan", outcome=out["scan"], waited_seconds=record.since(start))
            return out

    async def _complete_run(self, run: AnalysisResult, run_id: str, wait_seconds: float) -> dict:
        out: dict = {"run_id": run_id, "status": run.status, "newly_supported": []}
        if not self.sources.annotators_active():
            return out | {
                "scan": "no annotator",
                "note": "No text annotator is active, so there is no scan to take in.",
            }
        try:
            # At least a few seconds: enough to collect a job that has finished, which is the usual case.
            limit = max(COLLECT_SECONDS, float(wait_seconds))
            asked = asyncio.gather(
                self.sources.annotate(run.text, fast_only=True), self.sources.annotate(run.text, slow_only=True)
            )
            fast, slow = await asyncio.wait_for(asked, timeout=limit)
        except TimeoutError:
            return out | {
                "scan": "running",
                "next": "The scan has not answered yet and the run is unchanged. Ask again in a minute or two: the "
                "job is remembered and is asked for before anything new is queued (PubTator often needs 1-3 "
                "minutes).",
            }
        # Read the run again: what a person or another call saved to it during the wait is kept. From here
        # to the save nothing is waited for.
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"no run '{run_id}'")
        warnings = slow.get("warnings", [])  # a fast annotator that failed is not the scan the run waits for
        before = {id(a): a.text_support for a in run.annotations}
        known = {_hint_key(h) for h in run.outside_annotations}
        found = {_hint_key(h): h for h in fast.get("hints", []) + slow.get("hints", [])}
        new = [h for k, h in found.items() if k not in known]
        # An annotator that answered in full is believed about its places: an ID it had only in part, because the
        # bridge to MONDO was down, gives way to the one it has now.
        part = {x["source"] for got in (fast, slow) for x in got.get("failed", [])}
        places = {(h.get("source"), *_hint_key(h)[2:]) for h in found.values() if h.get("source") not in part}
        run.outside_annotations = [
            h
            for h in run.outside_annotations
            if _hint_key(h) in found or (h.get("source"), *_hint_key(h)[2:]) not in places
        ]
        rejected = {e.curie for e in self.store.entries_in_text(run.text) if e.status == "rejected"}
        _take_in_scan(run, run.outside_annotations + new, rejected, self._review_missed(), self._code_systems())
        # What an earlier attempt said of the scan is replaced by what is true now.
        waited = any(n.startswith(SCAN_NOTE) for n in run.notes)
        run.notes = [n for n in run.notes if not n.startswith(SCAN_NOTE)]
        if warnings:
            run.notes += [f"{SCAN_NOTE} {w}" for w in warnings]
        elif slow.get("annotators") and (waited or new):
            run.notes.append(f"{SCAN_NOTE} taken in after the analysis ({', '.join(slow['annotators'])})")
        _replace_failures(
            run, SCAN_STEPS, [*_scan_failures(fast, "text annotator"), *_scan_failures(slow, "text scan")]
        )
        status_was = run.status
        if run.status != "reviewed":  # a person's review is not undone by a scan
            _flag_no_ids(run)
            run.learned += self._settle_check(run)
        self.store.save_run(run)
        every = [*fast.get("warnings", []), *warnings]
        return out | {
            "scan": "incomplete" if warnings else "complete",
            "annotators": [*fast.get("annotators", []), *slow.get("annotators", [])],
            "hints_added": len(new),
            "newly_supported": [
                {"mention": a.mention, "curie": a.curie, "text_support_was": before[id(a)]}
                for a in run.annotations
                if a.text_support == "annotator" and before[id(a)] != "annotator"
            ],
            "possibly_missed": run.possibly_missed,
            "status_was": status_was,
            "status": run.status,
            "review_reasons": run.review_reasons,
            **({"warnings": every} if every else {}),
        }

    async def scan_result(self, scan_id: str, wait_seconds: float = 0) -> dict:
        """The result of a background scan started by scan_text or what_does_this_refer_to."""
        return await self.sources.scan_result(scan_id, wait_seconds)

    async def identify(self, text: str) -> dict:
        """Identifiers already written in the text (OMIM 219700, ICD-10 E84.0, rs113993960, CAS 60-18-4, ...)
        and what each one refers to."""
        return {"identifiers": await self.identifiers.resolve(text)}

    def key_help(self, source_id: str) -> dict:
        spec = self.sources.spec(source_id)
        if spec is None:
            return {"error": f"no source '{source_id}'"}
        if not spec.key:
            return {"source": source_id, "note": "This source does not use an API key."}
        return {**key_help(spec), "status": self.sources.state(spec)}

    async def resolve(self, curie: str):
        """Look an ID up wherever it lives (OLS, MyGene, or the source that owns its prefix)."""
        return await self.sources.resolve(curie)

    async def analyze(
        self,
        text: str,
        focus: str | None = None,
        exclude_examples: set[str] | None = None,
        save: bool = True,
        light: bool = False,  # skip the slow text scan and literature connections (evaluate only scores IDs)
    ) -> AnalysisResult:
        if self.brain is None:
            raise BrainUnavailable(self._no_brain())
        text = text.strip()
        if not text:
            raise ValueError("text is empty")
        run_id = self.store.new_run_id()
        if not save:  # a test of the model, which leaves no run
            return await self._analyze(run_id, text, focus, exclude_examples, save, light)
        with self._recorded(run_id, "analyze", text=text, focus=focus, brain=self.brain.name):
            return await self._analyze(run_id, text, focus, exclude_examples, save, light)

    async def _analyze(
        self, run_id: str, text: str, focus: str | None, exclude_examples: set[str] | None, save: bool, light: bool
    ) -> AnalysisResult:
        assert self.brain is not None
        started = time.perf_counter()
        made_with = self.store.fingerprint()  # now: what this run learns, or a person changes meanwhile, came later
        examples = self.store.similar_examples(text, exclude=exclude_examples)
        guidelines = self.store.list_guidelines()
        dictionary = [e for e in self.store.entries_in_text(text) if holds_elsewhere(e)]

        # Slow annotators (PubTator, a queue) are sent first and run alongside everything else; fast ones
        # (e.g. BioPortal) inform the reading.
        # With scan_in_analysis off the slow scan is a step of its own: only a result already kept is used.
        kept = {} if (self.store.config.get("literature") or {}).get("scan_in_analysis", True) else {"kept_only": True}
        slow = None if light else asyncio.create_task(self.sources.annotate(text, slow_only=True, **kept))
        try:
            fast = await self.sources.annotate(text, fast_only=True)
        except BaseException:
            if slow is not None:
                slow.cancel()
            raise
        clock = [time.perf_counter()]
        try:
            reading = await self.brain.read(text, examples, guidelines, dictionary, focus, hints=fast.get("hints", []))
            clock.append(time.perf_counter())
            mentions = _dedupe_mentions(reading.mentions)
            groundings = await self.grounder.ground_many(mentions, text=text, sources=reading.source_organisms)
            clock.append(time.perf_counter())
            ontologies = [self.store.ontologies_for(m.kind) for m in mentions]
            adjudication = await self.brain.choose(text, reading, groundings, ontologies, examples, guidelines)
            clock.append(time.perf_counter())
        except BaseException:
            if slow is not None:
                slow.cancel()
            raise

        by_index = {d.mention_index: d for d in adjudication.decisions}
        picks = []
        for i, g in enumerate(groundings):
            d = by_index.get(i)
            picks.append(
                {
                    "mention": g.mention.text,
                    "kind": g.mention.kind,
                    "implied": g.mention.implied,
                    "evidence": g.mention.evidence,
                    "curie": d.curie if d else None,
                    "match_type": d.match_type if d else "none",
                    "confidence": d.confidence if d else 0.0,
                    "rationale": d.rationale if d else NO_DECISION,
                }
            )
        try:
            result = await self._finalize(
                text=text,
                summary=reading.summary,
                function=reading.function,
                mechanism=reading.mechanism,
                why=reading.why,
                relations=reading.relations,
                picks=picks,
                groundings=groundings,
                run_id=run_id,
                sources_said=reading.source_organisms,
                brain=self.brain.name,
                examples_used=[e.id for e in examples],
            )
        except BaseException:
            if slow is not None:
                slow.cancel()
            raise
        clock.append(time.perf_counter())
        result.knowledge_fingerprint = made_with
        for g in groundings:
            for w in g.warnings:
                result.review_reasons.append(f"'{g.mention.text}': {w}")
        result.failed_lookups = (result.failed_lookups or []) + [
            _failed(src, step, g.mention.text, err, _LOST.get(step, "candidates may be missing"))
            for g in groundings
            for src, step, err in g._failed
        ]
        lit_cfg = self.store.config.get("literature") or {}

        spans: dict[str, float] = {}

        async def timed(name: str, coro):
            t = time.perf_counter()
            try:
                return await coro
            finally:
                spans[name] = round(time.perf_counter() - t, 1)

        async def wait_for_scan() -> dict:
            """The slow text scan (PubTator is a queue: often 1-2 minutes) gets scan_wait_seconds counted from
            the start of the analysis, not on top of it. After that the answer goes out without it, and says so."""
            if slow is None:
                return {"hints": []}
            limit = float(lit_cfg.get("scan_wait_seconds", 120))
            queue = self._slow_annotator()
            try:
                return await asyncio.wait_for(slow, timeout=max(0.0, limit - (time.perf_counter() - started)))
            except TimeoutError:
                return {
                    "hints": [],
                    "failed": [{"source": queue, "error": f"had not answered {limit:.0f} s into the analysis"}],
                    "warnings": [
                        f"had not answered {limit:.0f} s into the analysis (literature.scan_wait_seconds in "
                        "config.yaml), so its terms are not in this answer. The job is remembered: analyzing "
                        "the same text again within an hour asks for that job before queueing a new one. To "
                        "take its result into this run without asking the model again, use "
                        "complete_run_from_scan(run_id), or `biogrounder complete <run_id>`"
                    ],
                }
            except Exception as exc:
                return {
                    "hints": [],
                    "failed": [{"source": queue, "error": type(exc).__name__}],
                    "warnings": [f"failed ({type(exc).__name__}), so its terms are not in this answer"],
                }

        async def connect() -> dict:
            if light or not lit_cfg.get("connections_in_analysis", True):
                return {}
            try:
                return await self.literature_connections(self._literature_terms(result))
            except Exception as exc:
                return {"warnings": [f"the lookup failed ({type(exc).__name__})"]}

        async def noted_scan() -> dict:
            since = time.perf_counter()
            got = await wait_for_scan()
            if slow is not None:
                record.write(
                    "text_scan",
                    source=", ".join(got.get("annotators", [])) or "slow text annotators",
                    answered=not got.get("warnings"),
                    hits=len(got.get("hints", [])),
                    waited_seconds=record.since(since),  # after the model was done; the rest ran meanwhile
                    seconds_since_sent=record.since(started),
                    **({"why": got["warnings"]} if got.get("warnings") else {}),
                )
            return got

        late, connections, _ = await asyncio.gather(  # independent: run together
            timed("scan_wait", noted_scan()),
            timed("connect", connect()),
            # Terms a fast annotator already found in the text have support of their own and are not checked.
            timed("check", self._check_unnamed(result, {h["curie"] for h in fast.get("hints", [])})),
        )
        result.literature_connections = connections.get("connections", [])
        result.variant_links = connections.get("variant_links", [])
        result.notes += _connection_notes(result.run_id, connections)
        result.notes += [f"{SCAN_NOTE} {w}" for w in late.get("warnings", [])]
        rejected = {e.curie for e in dictionary if e.status == "rejected"}
        result.failed_lookups = (result.failed_lookups or []) + [
            *_connection_failures(connections),
            *_scan_failures(fast, "text annotator"),
            *_scan_failures(late, "text scan"),
        ]
        _settle(result)
        _take_in_scan(
            result, fast.get("hints", []) + late.get("hints", []), rejected, self._review_missed(), self._code_systems()
        )
        _flag_no_ids(result)
        result.status = "needs_review" if result.review_reasons else "auto"
        steps = ("read", "retrieve", "choose", "verify")
        result.timings = {s: round(b - a, 1) for s, (a, b) in zip(steps, itertools.pairwise(clock), strict=True)}
        result.timings |= {**spans, "total": round(time.perf_counter() - started, 1)}
        result.structured_output = getattr(self.brain, "mode", "") or ""
        result.model_served = getattr(self.brain, "served_model", "") or ""
        if save:
            if (rec := record.current()) is not None:
                given = sum(bool(a.curie) for a in result.annotations)
                rec.write("answer", status=result.status, terms=len(result.annotations), with_id=given)
                if rec.problem:
                    result.notes.append(f"the record of this run could not be written ({rec.problem})")
            result.learned = self.learn_from(result, source="usage")
            self.store.save_run(result)
        return result

    async def record_client_analysis(
        self,
        text: str,
        summary: str,
        function: str,
        mechanism: str,
        why: str,
        relations: list[Relation],
        annotations: list[dict],
        brain: str = "client",
        source_organisms: list[dict] | None = None,
    ) -> AnalysisResult:
        """Validate and save an analysis whose reasoning was done by the calling AI. `source_organisms`: where
        the method's material comes from, as the AI read it ([] when the text does not say; None, not judged)."""
        result = await self._finalize(
            text=text.strip(),
            summary=summary,
            function=function,
            mechanism=mechanism,
            why=why,
            relations=relations,
            picks=annotations,
            groundings=None,
            brain=brain,
            examples_used=[e.id for e in self.store.similar_examples(text)],
            sources_said=None if source_organisms is None else [SaidSource.model_validate(s) for s in source_organisms],
        )
        if self.store.config.get("check_unnamed_terms", True):
            result.awaiting_check = []
            self._settle_check(result)
        result.learned = self.learn_from(result, source="ai")
        self.store.save_run(result)
        return result

    async def connect_run(self, run_id: str) -> dict:
        """Literature connections for a saved run's grounded terms; stored on the run."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"run {run_id} not found")
        res = await self.literature_connections(self._literature_terms(run))
        asked = {a.curie for a in run.annotations if a.curie}
        run = self.store.get_run(run_id) or run  # what was saved to it during the wait (a review) is kept
        _take_connections(run, res)
        _drop_connections(run, asked)
        self.store.save_run(run)
        return {"run_id": run_id, **res}

    # ================================================================ asking again what did not answer
    async def retry_run(self, run_id: str, wait_seconds: float = 30) -> dict:
        """Ask again the outside lookups of a saved run that got no answer (failed_lookups with redo 'retry'),
        without the model: ID checks, codes and links, equivalent IDs, IDs written in the text, a source
        organism's ID, the text annotators and the literature connections. What the model chose stays as it was;
        a search the model chose from (redo 'analyze again') is not asked again, since only a new analysis can
        use its answer. A person's review is kept. Asking again when nothing failed changes nothing."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"no run '{run_id}'")
        with self._recorded(run_id, "retry"):
            return await self._retry_run(run, run_id, wait_seconds)

    async def _retry_run(self, run: AnalysisResult, run_id: str, wait_seconds: float) -> dict:
        out: dict = {"run_id": run_id, "status_was": run.status}
        listed = run.failed_lookups
        todo = [f for f in listed or [] if f.redo == "retry"]
        if not todo:
            if self._settle_missed(run):  # nothing to ask again, but what was possibly missed is said as it is now
                self.store.save_run(run)
            if listed is None:
                note = (
                    "This run was saved before failed lookups were listed (0.3.8), so only its notes say what "
                    "failed. `complete` and `connect --run` still redo the text scan and the literature "
                    "connections; anything else needs a new analysis."
                )
            else:
                note = "Nothing a retry can redo failed in this run." + (
                    " A search the model chose from did not answer: analyze the text again." if listed else ""
                )
            return out | _retry_answer(run, [], [], note=note)
        steps = {f.step for f in todo}
        if steps & SCAN_STEPS:
            scan = await self._complete_run(run, run_id, wait_seconds)
            out["scan"] = scan["scan"]
            run = self.store.get_run(run_id) or run
            if scan["scan"] == "no annotator":  # nothing to ask: what was not found stays missing, and says so
                why = "not asked again: no text annotator is active now"
                for f in run.failed_lookups or []:
                    if f.step in SCAN_STEPS:
                        f.error = why
        # Ask everything first, on a copy. Nothing is saved until the answers are in, and then into the run as
        # it is by then: a person may have reviewed or corrected it meanwhile.
        asked = run.model_copy(deep=True)
        before = run.model_copy(deep=True)
        res = None
        if "literature connections" in steps:
            try:
                res = await self.literature_connections(self._literature_terms(asked))
            except Exception as exc:
                res = {"connections": asked.literature_connections, "variant_links": asked.variant_links}
                res["warnings"] = [f"the lookup failed ({type(exc).__name__})"]
        again: list[FailedLookup] = []
        dropped = await self._retry_terms(asked, [f for f in todo if f.step in TERM_STEPS], again)
        fresh_ids: list[dict] = []
        if ids := {f.about for f in todo if f.step == "ID in text"}:
            fresh_ids = await self.identifiers.resolve(asked.text, only=ids)
            again += _id_failures(fresh_ids)
        found_ids: dict[str, SourceOrganism] = {}
        if names := {f.about for f in todo if f.step == "source organism"}:
            for s in asked.source_organisms or []:
                if s.curie is None and s.organism in names:
                    await self._source_id(s, asked.annotations, again)
                    found_ids[s.organism] = s
        # Take the answers into the run as it is now.
        run = self.store.get_run(run_id) or run
        if res is not None:
            _take_connections(run, res)
            _drop_connections(run, {a.curie for a in before.annotations if a.curie})
        kept = _take_terms(run, before, asked)
        again += [f for f in todo if f.step in TERM_STEPS and f.about in kept]  # changed meanwhile: not taken
        if fresh_ids:
            by_place = {(i.get("id"), i.get("start")): i for i in fresh_ids}
            run.identifiers_in_text = [by_place.get((i.get("id"), i.get("start")), i) for i in run.identifiers_in_text]
        for s in run.source_organisms or []:
            if s.curie is None and (got := found_ids.get(s.organism)) is not None:
                s.curie, s.label = got.curie, got.label
        redone = TERM_STEPS | {"ID in text", "source organism"}
        _replace_failures(run, set(), [])  # the list as it is, settled
        if run.failed_lookups is not None:
            run.failed_lookups = [f for f in run.failed_lookups if not (f.redo == "retry" and f.step in redone)]
            run.failed_lookups += again
            _settle(run)
        self._settle_missed(run)
        self.store.save_run(run)
        gone = [f for f in todo if f.about in dropped]
        return out | _retry_answer(run, todo, gone)

    async def _retry_terms(self, run: AnalysisResult, todo: list[FailedLookup], again: list[FailedLookup]) -> set[str]:
        """A term's lookups again, on `run` (a copy). An ID that could not be checked is checked as the model
        chose it, with all a term gets; otherwise only the extra that failed is asked for, and what it opens
        (Monarch and the curated links need a MONDO code an equivalent ID may give). Gives the IDs the run no
        longer has (a person corrected them), whose failures are moot."""
        systems = self.store.config.get("code_systems") or {}
        steps: dict[str, set[str]] = {}
        for f in todo:
            steps.setdefault(f.about, set()).add(f.step)
        have = {a.curie for a in run.annotations if a.curie}
        check = [a for a in run.annotations if a.curie and "id check" in steps.get(a.curie, ())]
        for a in run.annotations:
            asked = steps.get(a.curie or "", set())
            if not asked or a in check:
                continue
            if "equivalent IDs" in asked:
                codes = {k: list(v) for k, v in a.codes.items()}
                await self._add_equivalents(a, systems, again)
                if a.codes != codes:
                    asked = asked | {"codes and links", "curated links"}
            if "codes and links" in asked:
                await self.add_monarch(a, systems, again)
            if "curated links" in asked:
                await self.add_curated(a, again)
            if "kind check" in asked:
                await self._check_kind(a, "", run.review_reasons, run.notes, again)
        if check:
            built = await self._finalize(
                text=run.text,
                summary="",
                function="",
                mechanism="",
                why="",
                relations=[],
                picks=[_pick(a) for a in check],
                groundings=None,
                brain=run.brain,
                examples_used=[],
                whole=False,
            )
            again += [f for f in built.failed_lookups or [] if f.step in TERM_STEPS]
            for old in check:
                new = next((b for b in built.annotations if b.mention == old.mention), None)
                if new is None:
                    continue
                if run.status == "reviewed" and new.curie != old.curie:
                    # A person confirmed this ID: checked again it would change, which is said, not done.
                    run.notes.append(
                        f"'{old.mention}': {old.curie}, confirmed by a person, was checked again: "
                        + (f"it is {new.id_check}, by {new.curie}" if new.curie else "it was not found")
                    )
                    continue
                checked = old.model_copy(update={k: getattr(new, k) for k in _CHECKED})
                checked.sources = list(dict.fromkeys([*old.sources, *new.sources]))
                support = [a.text_support for a in (old, new) if a.text_support]
                if new.curie != old.curie:
                    checked.text_support, checked.backward_check = new.text_support, None  # said of another term
                elif support:  # not looked up the first time, it could not be compared with the text
                    checked.text_support = min(support, key=SUPPORT_ORDER.index)
                run.annotations[run.annotations.index(old)] = checked
                run.review_reasons = [r for r in run.review_reasons if not _made_by_check(r, old.mention)]
                said = f"'{old.mention}' was read as "
                run.notes += [n for n in built.notes if n.startswith(said) and n not in run.notes]
            if run.status != "reviewed":
                run.review_reasons += [r for r in built.review_reasons if r not in run.review_reasons]
        return {f.about for f in todo} - have

    async def _add_equivalents(self, ann: Annotation, systems: dict, gaps: list[FailedLookup]) -> None:
        """The equivalent IDs of one term in the other ontologies config.yaml names (crosswalk), and their codes."""
        targets = (self.store.config.get("crosswalk") or {}).get(ontology_for_curie(ann.curie or ""), [])
        xrefs: list[str] = []
        for t in targets:
            try:
                xrefs += await self.ols.crosswalk(ann.curie, t)
            except Exception as exc:
                gaps.append(
                    _failed("ols", "equivalent IDs", ann.curie or "", exc, f"equivalent {t} IDs may be missing")
                )
        ann.xrefs = list(dict.fromkeys([*ann.xrefs, *xrefs]))
        for system, values in codes_from_xrefs(xrefs, systems).items():
            have = ann.codes.setdefault(system, [])
            have.extend(v for v in values if v not in have)

    def _not_for_annotation(self, ann: Annotation, term, reasons: list[str]) -> None:
        """A term its ontology marks as not for annotation (GO's gocheck_do_not_annotate: 'cellular process'),
        usually because it is too general to say anything. config.yaml not_for_annotation names the subsets."""
        markers = [_folded(m) for m in self.store.config.get("not_for_annotation", NOT_FOR_ANNOTATION) or []]
        marked = [s for s in term.subsets if any(m and m in _folded(s) for m in markers)]
        if marked:
            reasons.append(
                f"'{ann.mention}' -> {ann.curie} {term.label}: its ontology marks it as not for annotation "
                f"({', '.join(marked)}), usually as too general; a more specific term is wanted"
            )

    async def _check_kind(
        self, ann: Annotation, namespace: str, reasons: list[str], notes: list[str], gaps: list[FailedLookup]
    ) -> None:
        """Is the term the kind of thing it was chosen as? config.yaml kind_branches names, for each kind and
        prefix, the term its terms must come under: GO:0008150 for a process. A GO term of another branch is
        listed as the kind it is (a function chosen for a process); a term no kind fits is sent to review."""
        branches = {
            kind: {str(p).upper(): ([r] if isinstance(r, str) else list(r or [])) for p, r in (by or {}).items()}
            for kind, by in (self.store.config.get("kind_branches", KIND_BRANCHES) or {}).items()
        }
        prefix = (ann.curie or "").split(":")[0].upper()
        roots = (branches.get(ann.kind) or {}).get(prefix)
        if not roots or not ann.curie:
            return
        if namespace and all(r in GO_BRANCHES for r in roots):  # GO says its branch in the term itself
            under = namespace in {GO_BRANCHES[r] for r in roots}
        else:
            try:
                under = ann.curie in roots or bool(set(roots) & await self.ols.ancestors(ann.curie))
            except Exception as exc:
                lost = f"whether it is a {_said_kind(ann.kind)} is not checked"
                gaps.append(_failed("ols", "kind check", ann.curie, exc, lost))
                return
        if under:
            return
        fits = None
        if namespace:
            go = [k for k, by in branches.items() if k in GO_KINDS]
            fits = next((k for k in go if namespace in {GO_BRANCHES.get(r) for r in branches[k].get(prefix, [])}), None)
        if fits is not None:
            notes.append(
                f"'{ann.mention}' was read as a {_said_kind(ann.kind)}; {ann.curie} {ann.label} is a "
                f"{_said_kind(fits)} in GO, so it is listed as one"
            )
            ann.kind = fits
            return
        reasons.append(
            f"'{ann.mention}' -> {ann.curie} {ann.label} is not under {' or '.join(roots)}, where its ontology keeps "
            f"{_said_kind(ann.kind)} terms: it may be another kind of thing (in HP, a mode of inheritance or a "
            "frequency is not a phenotype)"
        )

    def _settle_missed(self, run: AnalysisResult) -> bool:
        """What the annotators found and the run has not, for the IDs the run has now, and the status that
        follows: a run saved before this was a review reason is put right. A person's review is not undone.
        Asks nothing outside. Says whether the run changed."""
        if run.status == "reviewed":
            return False
        before = (run.status, list(run.review_reasons), list(run.possibly_missed), run.awaiting_check)
        rejected = {e.curie for e in self.store.entries_in_text(run.text) if e.status == "rejected"}
        _take_in_scan(run, run.outside_annotations, rejected, self._review_missed(), self._code_systems())
        _flag_no_ids(run)
        run.learned += self._settle_check(run)
        return (run.status, run.review_reasons, run.possibly_missed, run.awaiting_check) != before

    async def _other_counterparts(self, genes: list[Annotation], gaps: list[FailedLookup] | None) -> None:
        """The text's gene has a counterpart in each species genes are searched in: name them all, so that the
        one chosen is not mistaken for the only one ('Bsep' in rat: the human and the mouse gene alike)."""
        for a in genes:
            a.other_counterparts = []
        own = list(dict.fromkeys(c.gene for a in genes for c in a.counterpart_of))
        if not own:
            return
        searched = str(self.store.config.get("gene_species", "human,mouse"))
        same, why = await self.sources.counterparts(own, searched_taxa(searched))
        if why and gaps is not None:
            lost = "the text's gene in the other searched species is not named"
            gaps += [_failed("ncbi_orthologs", "counterparts", g, why, lost) for g in own if g not in same]
        for a in genes:
            theirs = [c for o in a.counterpart_of for c in same.get(o.gene, []) if c.gene != a.curie]
            a.other_counterparts = list({c.gene: c for c in theirs}.values())

    def _code_systems(self) -> dict:
        return self.store.config.get("code_systems") or {}

    def _review_missed(self) -> bool:
        """config.yaml review_possibly_missed: does a term the annotators found and the run has not send the run
        to review?"""
        return bool(self.store.config.get("review_possibly_missed", True))

    def _slow_annotator(self) -> str:
        """The ID of the slow text annotator, for a scan that did not answer in time."""
        found = self.sources.batch_annotator()
        return found[0] if found else "pubtator_text"

    def _lookup_source(self, curie: str) -> str:
        """The service an ID is checked with."""
        owner = self.sources.owner_of(curie)
        return owner.id if owner is not None else "ols"

    async def _finalize(
        self,
        *,
        text: str,
        summary: str,
        function: str,
        mechanism: str,
        why: str,
        relations: list[Relation],
        picks: list[dict],
        groundings: list[Grounding] | None,
        brain: str,
        examples_used: list[str],
        run_id: str | None = None,
        sources_said: list[SaidSource] | None = None,
        whole: bool = True,
    ) -> AnalysisResult:
        """`whole`: a whole run. Without it (terms added to a run, or checked again), the IDs written in the text
        and the counterpart genes, which are the run's, are left to the run."""
        cfg = self.store.config
        threshold = float(cfg.get("review_threshold", 0.6))
        crosswalk_targets: dict = cfg.get("crosswalk", {})
        systems: dict = cfg.get("code_systems") or {}
        reasons: list[str] = []
        notes: list[str] = []
        gaps: list[FailedLookup] = []  # lookups a source did not answer

        def unverified(ann: Annotation, chosen, exc: Exception, source: str) -> Annotation:
            """The lookup failed (outage), so the ID is kept as chosen, marked unverified, and sent for review."""
            ann.id_check = "unverified"
            gaps.append(_failed(source, "id check", ann.curie or "", exc, "the ID is not checked"))
            if chosen is not None:
                ann.label, ann.ontology = chosen.label, chosen.ontology
                ann.text_support = text_support(
                    text, chosen.label, chosen.synonyms, ann.evidence, ann.implied, ann.mention, ann.kind
                )
            reasons.append(
                f"'{ann.mention}': {ann.curie} could not be verified ({type(exc).__name__}; the service may be "
                "down); kept for review"
            )
            return ann

        async def build(i: int, p: dict) -> Annotation:
            ann = Annotation(
                mention=p.get("mention", ""),
                kind=p.get("kind") or "other",
                implied=bool(p.get("implied", False)),
                evidence=p.get("evidence", "") or "",
                curie=(p.get("curie") or None),
                match_type=p.get("match_type") or ("none" if not p.get("curie") else "exact"),
                confidence=_confidence(p.get("confidence")),
                rationale=p.get("rationale", "") or "",
                label_given=(p.get("label") or "").strip() or None,
            )
            cands = groundings[i].candidates if groundings else []
            ann.alternatives = [c.curie for c in cands if c.curie != ann.curie][:4]
            if not ann.curie:
                ann.match_type, ann.confidence = "none", 0.0
                return ann
            chosen = next((c for c in cands if c.curie == ann.curie), None)
            if ann.curie.split(":")[0].upper() in self.MONARCH_PREFIXES and (mon := self.sources.adapter("monarch")):
                _background(mon.entity(ann.curie))  # warms the shared cache for add_monarch below
            if groundings is not None and chosen is None:
                reasons.append(f"'{ann.mention}': model chose {ann.curie}, which was not a candidate; dropped")
                ann.rationale = f"[dropped {ann.curie}: not among retrieved candidates] {ann.rationale}"
                ann.curie, ann.match_type, ann.confidence = None, "none", 0.0
                return ann
            if chosen is not None and chosen.matched_as:
                # Only the end of the phrase names this term ('hepatocytes' in 'primary rat hepatocytes').
                if ann.match_type == "exact":
                    ann.match_type = "broader"
                ann.rationale = f"[found by the shorter phrase '{chosen.matched_as}'] {ann.rationale}"
            if chosen is not None and chosen.by_gene:
                # No term has the phrase's name: this is a disease its gene is recorded as causing.
                ann.rationale = f"[a disease {chosen.by_gene} causes, by Monarch] {ann.rationale}"
            if ann.curie.startswith("NCBIGene:"):  # genes come from MyGene.info, not OLS
                gene = chosen if chosen is not None and chosen.ontology == "ncbigene" and "(" in chosen.label else None
                if gene is None:
                    try:
                        gene = await self.genes.get(ann.curie)
                    except Exception as exc:
                        return unverified(ann, chosen, exc, "mygene")
                if gene is None:
                    reasons.append(f"'{ann.mention}': {ann.curie} not found in MyGene.info; dropped")
                    ann.rationale = f"[dropped {ann.curie}: not found] {ann.rationale}"
                    ann.curie, ann.match_type, ann.confidence = None, "none", 0.0
                    return ann
                ann.ontology, ann.label, ann.xrefs = "ncbigene", gene.label, list(gene.xrefs)
                _check_label(ann, [gene.label, *gene.synonyms], reasons)
                ann.id_check = "valid"
                symbol, _, name = gene.label.partition(":")
                names = [symbol.split("(")[0].strip(), name.strip(), *gene.synonyms]
                ann.text_support = text_support(
                    text, None, names, ann.evidence, ann.implied, ann.mention, own=names[:1]
                )
                ann.codes = codes_from_xrefs([ann.curie, *gene.xrefs], systems)
                ann.sources = chosen.source.split(",") if chosen is not None else []
                await self.add_monarch(ann, systems, gaps)
                return ann
            # Verify the ID really exists and is current, with whichever service is its authority.
            try:
                term = await self.sources.resolve(ann.curie)
            except Exception as exc:
                return unverified(ann, chosen, exc, self._lookup_source(ann.curie))
            if term is None:
                if chosen is not None:  # the search found it, the lookup did not (an ID quirk); trust the hit
                    ann.label, ann.ontology, ann.id_check = chosen.label, chosen.ontology, "unverified"
                    ann.text_support = text_support(
                        text, chosen.label, chosen.synonyms, ann.evidence, ann.implied, ann.mention, ann.kind
                    )
                    return ann
                reasons.append(f"'{ann.mention}': {ann.curie} not found at its source; dropped")
                ann.rationale = f"[dropped {ann.curie}: not found] {ann.rationale}"
                ann.curie, ann.match_type, ann.confidence = None, "none", 0.0
                return ann
            ann.id_check = "valid"
            names = [term.label, term.label.removeprefix("obsolete "), *term.synonyms]
            if term.obsolete:
                # The ontology's own replacement is the right answer when there is exactly one (OntoGPT does the same).
                new = _replacement_curie(term.replaced_by)
                try:
                    replacement = await self.sources.resolve(new) if new else None
                except Exception as exc:
                    replacement = None
                    gaps.append(
                        _failed(
                            self._lookup_source(new or ""),
                            "id check",
                            ann.curie,
                            exc,
                            f"{new}, which replaces it, is not checked",
                        )
                    )
                    reasons.append(
                        f"'{ann.mention}': {new}, which replaces {ann.curie}, could not be looked up "
                        f"({type(exc).__name__})"
                    )
                if replacement is not None and not replacement.obsolete:
                    reasons.append(f"'{ann.mention}': {ann.curie} is obsolete; replaced by {replacement.curie}")
                    ann.rationale = f"[{ann.curie} is obsolete; replaced by {replacement.curie}] {ann.rationale}"
                    ann.curie, term, ann.id_check = replacement.curie, replacement, "replaced"
                else:
                    reasons.append(
                        f"'{ann.mention}': {ann.curie} is obsolete"
                        + (f" (see {term.replaced_by})" if term.replaced_by else "")
                    )
                    if ann.confidence > 0.3:
                        ann.model_confidence, ann.confidence = ann.confidence, 0.3
                    ann.id_check = "obsolete"
            ann.label, ann.ontology = term.label, term.ontology
            _check_label(ann, [*names, term.label, *term.synonyms], reasons)
            self._not_for_annotation(ann, term, reasons)
            if ann.id_check != "obsolete":  # an obsolete term has no place in the tree any more
                await self._check_kind(ann, term.namespace, reasons, notes, gaps)
            if ann.match_type == "exact" and ann.kind not in NO_SHORTER and not (chosen and chosen.matched_as):
                # The same rule without the search's word for it: an answer the calling AI built from
                # ground_terms, or a query that already was the head word. A term named only by the end of
                # the phrase is broader than the phrase, whatever the answer called it.
                form = named_by_end(ann.mention, [term.label, *term.synonyms])
                if form and "[only the shorter phrase" not in ann.rationale:
                    ann.match_type = "broader"
                    ann.rationale = f"[only the shorter phrase '{form}' names this term] {ann.rationale}"
            ann.text_support = text_support(
                text,
                term.label,
                [*term.synonyms, *(chosen.synonyms if chosen is not None else [])],
                ann.evidence,
                ann.implied,
                ann.mention,
                ann.kind,
            )
            ann.sources = chosen.source.split(",") if chosen is not None else []
            ann.related = [dict(r) for r in term.related]  # e.g. what a cell line was derived from
            targets = crosswalk_targets.get(ontology_for_curie(ann.curie), [])
            xrefs: list[str] = []
            for t in targets:
                try:
                    xrefs += await self.ols.crosswalk(ann.curie, t)
                except Exception as exc:
                    gaps.append(_failed("ols", "equivalent IDs", ann.curie, exc, f"equivalent {t} IDs may be missing"))
            ann.xrefs = list(dict.fromkeys(xrefs))
            all_xrefs = [ann.curie, *term.xrefs, *ann.xrefs, *(chosen.xrefs if chosen is not None else [])]
            ann.codes = codes_from_xrefs(all_xrefs, systems)
            await asyncio.gather(self.add_monarch(ann, systems, gaps), self.add_curated(ann, gaps))
            return ann

        annotations, identifiers = await asyncio.gather(
            asyncio.gather(*(build(i, p) for i, p in enumerate(picks))),
            self.identifiers.resolve(text) if whole else asyncio.sleep(0, []),
        )
        annotations = _merge_same_id(list(annotations), notes, threshold)
        organisms = (
            await self._source_organisms(sources_said, annotations, text, notes, gaps)
            if sources_said is not None
            else None
        )
        if whole:
            notes += await self._label_counterparts(annotations, groundings or [], text, organisms, gaps)
        gaps += _id_failures(identifiers)  # the text names it, and nobody could say what it is
        # A phrase left without an ID is reported, but is not by itself a reason for a person to look:
        # a doubtful ID is. Set review_ungrounded: true in config.yaml to send those runs to review too.
        ungrounded = reasons if cfg.get("review_ungrounded", False) else notes
        for a in annotations:
            if a.curie and a.confidence < threshold:
                reasons.append(f"'{a.mention}' -> {a.curie} has low confidence ({a.confidence:.2f})")
            if a.curie and a.text_support == "none":
                reasons.append(unsupported_reason(a))
            if not a.curie and a.rationale == NO_DECISION:
                # Not a decision to leave it out: the model's answer stopped short, so a person should look.
                reasons.append(f"'{a.mention}': the model returned no decision for it")
            elif not a.curie and not a.implied:
                ungrounded.append(f"'{a.mention}' could not be grounded")
        result = AnalysisResult(
            run_id=run_id or self.store.new_run_id(),
            created=now(),
            failed_lookups=gaps,
            biogrounder_version=__version__,
            knowledge_fingerprint=self.store.fingerprint(),
            text=text,
            summary=summary,
            function=function,
            mechanism=mechanism,
            why=why,
            relations=relations,
            annotations=annotations,
            status="needs_review" if reasons else "auto",
            review_reasons=list(dict.fromkeys(reasons)),
            notes=list(dict.fromkeys(notes)),
            brain=brain,
            examples_used=examples_used,
            identifiers_in_text=identifiers,
            source_organisms=organisms,
        )
        _flag_no_ids(result)
        _settle(result)
        return result

    async def _source_organisms(
        self,
        said: list[SaidSource],
        annotations: list[Annotation],
        text: str,
        notes: list[str],
        gaps: list[FailedLookup],
    ) -> list[SourceOrganism]:
        """Where the method's material comes from, as the reading said it, each with its NCBITaxon ID.

        The reading judges what the method itself uses; this only finds what that is. A word for a common species
        ('murine', 'mice', 'Homo sapiens') means that species; another organism gets the ID chosen for the same
        words among the run's terms, or the one a search names exactly. A cell line the reading lists without its
        species gets the species its record gives. The words are checked against the text and the organism; what
        does not fit is kept and noted."""
        lines = [a for a in annotations if a.kind == "cell_line" and a.curie]
        out: list[SourceOrganism] = []
        for s in said:
            organism, quote = s.organism.strip(), s.quote.strip()
            if not (organism or quote):
                continue
            line = next(
                (a for a in lines if quote and any(in_text(quote, m) for m in (a.mention, *a.other_mentions) if m)),
                None,
            )
            missing = spans_not_in(text, quote) if quote else []
            found = SourceOrganism(
                organism=organism,
                quote=quote,
                quote_in_text=bool(spans_of(quote)) and not missing,
                spans_not_in_text=missing,
            )
            if not found.quote_in_text:
                where = (
                    "these words are"
                    if len(spans_of(quote)) < 2
                    else f"{len(missing)} of its {len(spans_of(quote))} spans are"
                )
                notes.append(
                    f"source organism '{organism or quote}': {where} not in the text "
                    f"({'; '.join(repr(s) for s in missing) or repr(quote)})"
                )
            if organism:
                taxon = taxon_named(organism)
                if taxon is not None:
                    found.curie, found.label = f"NCBITaxon:{taxon}", scientific_name(taxon)
                else:
                    await self._source_id(found, annotations, gaps)
                taxa = taxa_in(quote) | ({taxon_named(m) for m in ((line.mention,) if line else ())} - {None})
                if not (in_text(quote, organism) or (taxon is not None and taxon in taxa) or line is not None):
                    notes.append(f"source organism '{organism}': the words given for it ('{quote}') do not name it")
            elif line is not None:
                _from_line(found, line)
                if found.curie is None:
                    notes.append(f"source organism: the record of {line.curie} ('{quote}') gives no species")
            else:
                notes.append(f"source organism: '{quote}' names no organism, and no cell line of this run")
                continue
            out.append(found)
        merged: dict[str, SourceOrganism] = {}  # one entry for each species, however it was called
        for f in out:
            merged.setdefault(f.curie or f"?{normalize(f.organism or f.quote)}", f)
        return list(merged.values())

    async def _source_id(self, found: SourceOrganism, annotations: list[Annotation], gaps: list[FailedLookup]) -> None:
        """The ID of an organism that is not a common laboratory species: the run's own term for the same words,
        else the candidate a search names exactly. A search that failed is said."""
        mine = next(
            (
                a
                for a in annotations
                if a.kind == "organism" and a.curie and normalize(a.mention) == normalize(found.organism)
            ),
            None,
        )
        if mine is not None:
            found.curie, found.label = mine.curie, mine.label
            return
        [g] = await self.grounder.ground_many([Mention(text=found.organism, kind="organism", query=found.organism)])
        wanted = {normalize(found.organism)}
        hit = next((c for c in g.candidates if self.grounder._lexical(c, wanted) >= NAME_MATCH), None)
        if hit is not None:
            found.curie, found.label = hit.curie, hit.label
        else:
            missing = "its ID may be missing"
            gaps += [_failed(src, "source organism", found.organism, err, missing) for src, _, err in g._failed]

    async def _label_counterparts(
        self,
        annotations: list[Annotation],
        groundings: list[Grounding],
        text: str,
        sources: list[SourceOrganism] | None = None,
        gaps: list[FailedLookup] | None = None,
    ) -> list[str]:
        """Label each gene that is the counterpart of the text's own (counterpart_of), and say in a note what
        is known of every gene shown for another species than the text's."""
        gene_species = str(self.store.config.get("gene_species", "human,mouse"))
        # What the search went by counts too: 'hepatocytes' looked up as 'rat hepatocyte'. An organism's ID is
        # the one chosen for it, and the best one offered only where none was chosen.
        with_id = {a.mention for a in annotations if a.kind == "organism" and a.curie}
        offers = [offered_concept(g) for g in groundings if g.mention.text not in with_id]
        stated = None if sources is None else [Concept("organism", [s.organism], s.curie, s.label) for s in sources]
        about = species_of([*map(_concept, annotations), *offers], text, stated)
        missing = not_searched(about.named, gene_species)
        if not missing:
            return []
        foreign = _foreign_genes(annotations, about)
        found, why = await self.sources.counterparts([a.curie or "" for a in foreign], [s.taxon for s in missing])
        if why and gaps is not None and (unasked := [a.curie or "" for a in foreign if a.curie not in found]):
            lost = "whether the gene is the counterpart of the text's own is not known"
            gaps += [_failed("ncbi_orthologs", "counterparts", c, why, lost) for c in unasked]
        for a in foreign:
            a.counterpart_of = found.get(a.curie or "", [])
            a._of_another_species = True
        # The text's gene has a counterpart in each species genes are searched in: name them all, so that the
        # one chosen is not mistaken for the only one ('Bsep' in rat: the human and the mouse gene alike).
        await self._other_counterparts(foreign, gaps)
        offered = {c.curie: c for g in groundings for c in g.candidates if c.counterpart_of}
        return _species_notes(annotations, gene_species, set(found), why, offered, about)

    # ================================================================ connections in the literature
    # PubTator relation types. Symmetric ones read the same both ways; for the directed ones the
    # direction only means something when a chemical acts on a gene or disease (PubTator orders
    # gene-disease rows disease -> gene whatever the meaning).
    SYMMETRIC = frozenset(
        {
            "associate",
            "interact",
            "bind",
            "positive_correlate",
            "negative_correlate",
            "compare",
            "cotreat",
            "drug_interact",
        }
    )
    DIRECTED = frozenset({"treat", "cause", "prevent", "inhibit", "stimulate"})
    # Which terms are connected first when a text has more than max_entities.
    KIND_ORDER: ClassVar[dict[str, int]] = {"gene": 0, "chemical": 1, "disease": 2, "phenotype": 3, "variant": 4}
    # Which of two terms is written first, where the relation does not say: 'rs334 cause sickle cell disease'.
    WRITTEN_ORDER: ClassVar[dict[str, int]] = {"gene": 0, "chemical": 1, "variant": 2, "disease": 3, "phenotype": 4}
    LITERATURE_NOTE = (
        "Relations PubTator3 mined automatically from PubMed abstracts and articles, not curated facts. "
        "'directed' is true only for a chemical acting on a gene, variant or disease; other relations are "
        "listed gene first and do not say which acts on which. Gene evidence is pooled across species "
        "(PubTator keys genes by symbol), and phenotypes are matched to MeSH disease terms by name. "
        "The word for a relation can be wrong, above all for variants: a drug that restores a mutant "
        "protein is often listed as 'inhibit'. "
        "Read the example papers before relying on a connection."
    )

    def _connection(self, typ: str, n: int, src: dict, dst: dict) -> dict:
        directed = typ in self.DIRECTED and src.get("kind") == "chemical"
        order = self.WRITTEN_ORDER
        if not directed and order.get(dst.get("kind"), 9) < order.get(src.get("kind"), 9):
            src, dst = dst, src
        return {
            "subject": src["labels"][0] if src.get("labels") else src["name"],
            "subject_id": src["curies"][0] if src.get("curies") else src.get("curie"),
            "relation": typ,
            "directed": directed,
            "object": dst["labels"][0] if dst.get("labels") else dst["name"],
            "object_id": dst["curies"][0] if dst.get("curies") else dst.get("curie"),
            "publications": n,
            **({"subject_ids": src["curies"]} if len(src.get("curies") or []) > 1 else {}),
            **({"object_ids": dst["curies"]} if len(dst.get("curies") or []) > 1 else {}),
        }

    async def _variant_links(
        self, lit, variants: list[dict], known: dict[str, dict | Exception | None], warnings: list[str]
    ) -> list[dict]:
        """For each variant, the diseases and chemicals the literature links it to most, whether or not the
        text names them. A variant with none gets a note that says why, so silence is never read as 'none'."""
        cfg = self.store.config.get("literature") or {}
        min_pubs, per_kind = int(cfg.get("min_publications", 3)), int(cfg.get("links_per_variant", 3))

        async def linked(pid: str, kind: str) -> list[dict]:
            found: dict[str, dict[str, int]] = {}
            for r in await lit.relations(pid, kind):
                other = r.get("target") if r.get("source") == pid else r.get("source")
                n = int(r.get("publications") or 0)
                if other and other != pid and n >= min_pubs:
                    rels = found.setdefault(other, {})
                    rels[r["type"]] = max(n, rels.get(r["type"], 0))
            top = sorted(found.items(), key=lambda x: -max(x[1].values()))[:per_kind]
            refs = await asyncio.gather(*(self._from_pubtator(lit, other) for other, _ in top))
            return [
                {
                    "kind": kind,
                    "pubtator_id": ref["pubtator_id"],
                    "id": ref.get("curie") or (f"MESH:{ref['mesh']}" if ref.get("mesh") else None),
                    "label": ref.get("label") or ref["name"],
                    "relations": [
                        {"relation": t, "publications": n} for t, n in sorted(rels.items(), key=lambda x: -x[1])
                    ],
                }
                for ref, (_, rels) in zip(refs, top, strict=True)
            ]

        async def one(t: dict) -> dict:
            out = {
                "id": t["curie"],
                "label": t.get("label") or rs_number(t["curie"]),
                "about": "background mined from PubMed (PubTator3), not stated by the text",
                "links": [],
            }
            try:
                e = known[t["curie"]] if t["curie"] in known else await lit.entity_id(t)
            except Exception as exc:
                e = exc
            if isinstance(e, Exception):
                if t["curie"] not in known:  # otherwise it is among the warnings already
                    warnings.append(f"PubTator3 did not answer for {t['curie']}: {e}")
                return {**out, "note": f"PubTator3 did not answer: {e}"}
            if not e:
                return {**out, "note": "PubTator3 has no entry for this rs number"}
            kinds = ("disease", "chemical")
            answers = await asyncio.gather(*(linked(e["pubtator_id"], k) for k in kinds), return_exceptions=True)
            failed = []
            for kind, got in zip(kinds, answers, strict=True):
                if isinstance(got, BaseException):
                    failed.append(f"PubTator3 did not answer for its {kind}s: {got}")
                else:
                    out["links"] += got
            if failed:
                out["note"] = "; ".join(failed)
                warnings.extend(f"{t['curie']}: {f}" for f in failed)
            elif not out["links"]:
                out["note"] = f"PubTator3 lists no disease or chemical for it in {min_pubs} or more papers"
            return out

        return list(await asyncio.gather(*(one(t) for t in variants)))

    @staticmethod
    def _literature_terms(run: AnalysisResult) -> list[dict]:
        """What of a run can be connected: its grounded terms, and the rs numbers written in its text."""
        written = [
            {"curie": i["id"], "label": (i.get("refers_to") or {}).get("label")}
            for i in run.identifiers_in_text
            if rs_number(i.get("id"))
        ]
        return [a.model_dump() for a in run.annotations if a.curie] + written

    async def literature_connections(self, terms: list[dict], with_papers: bool = True) -> dict:
        """How grounded genes, diseases, chemicals and variants (rs numbers) are connected in PubMed, from
        PubTator3's mined relations (treat, cause, associate, inhibit, ...), with paper counts and example
        papers. `variant_links` adds what each variant is linked to beyond the terms given."""
        lit = self.sources.literature()
        if lit is None:
            return {"connections": [], "variant_links": [], "note": "the pubtator source is not active"}
        terms = [
            {**t, "curie": f"dbSNP:{rs}", "kind": "variant", "label": t.get("label") or rs}
            if (rs := rs_number(t.get("curie")))
            else t
            for t in terms
        ]
        cfg = self.store.config.get("literature") or {}
        max_entities = int(cfg.get("max_entities", 8))
        min_pubs = int(cfg.get("min_publications", 3))
        uniq = list({t["curie"]: t for t in terms if t.get("curie")}.values())
        covered = [t for t in uniq if (t.get("kind") or "") in lit.CONCEPTS]
        covered.sort(key=lambda t: self.KIND_ORDER.get(t.get("kind") or "", 9))  # genes, chemicals, diseases first
        entities: dict[str, dict] = {}  # one per PubTator entity; several of our IDs can share one
        known: dict[str, dict | Exception | None] = {}  # what PubTator said of each ID it was asked for
        not_mapped, skipped = [], []
        warnings: list[str] = [t["lookup_error"] for t in uniq if t.get("lookup_error")]
        for t in covered:
            if len(entities) >= max_entities:
                skipped.append(t["curie"])
                continue
            try:
                e = known[t["curie"]] = await lit.entity_id(t)
            except Exception as exc:  # not the same as having no entry for it
                known[t["curie"]] = exc
                warnings.append(f"PubTator3 did not answer for {t['curie']}: {exc}")
                continue
            if not e:
                not_mapped.append(t["curie"])
                continue
            ent = entities.setdefault(e["pubtator_id"], {**e, "kind": t.get("kind"), "curies": [], "labels": []})
            ent["curies"].append(t["curie"])
            ent["labels"].append(t.get("label") or e["name"])
        rows: dict[tuple, dict] = {}
        ids = list(entities)
        sem = asyncio.Semaphore(int(cfg.get("parallel_requests", 4)))  # PubTator still paces request starts

        async def pair(a: str, b: str) -> tuple[str, str, list[dict]]:
            async with sem:
                try:
                    return a, b, await lit.relations(a, b)
                except Exception as exc:  # say so: a failed query must not look like "no connection"
                    warnings.append(
                        f"PubTator3 did not answer for {entities[a]['curies'][0]} - {entities[b]['curies'][0]}: {exc}"
                    )
                    return a, b, []

        # One call per pair of distinct entities covers both directions.
        pairs = [(ids[i], ids[j]) for i in range(len(ids)) for j in range(i + 1, len(ids))]
        for a, b, rels in await asyncio.gather(*(pair(a, b) for a, b in pairs)):
            for r in rels:
                typ, n = r.get("type") or "associate", int(r.get("publications") or 0)
                src = a if r.get("source") == a else b
                dst = b if src == a else a
                key = (frozenset((a, b)), typ) if typ in self.SYMMETRIC else (src, dst, typ)
                if key not in rows or n > rows[key]["n"]:  # the two directions overlap: keep the larger
                    rows[key] = {"typ": typ, "n": n, "src": src, "dst": dst, "listed_as": r.get("listed_as") or typ}
        connections, weak = [], 0
        for r in rows.values():
            if r["n"] < min_pubs:
                weak += 1
                continue
            c = self._connection(r["typ"], r["n"], entities[r["src"]], entities[r["dst"]])
            c["_q"] = (r["src"], r["dst"], r["listed_as"], frozenset((r["src"], r["dst"])))
            connections.append(c)
        pair_total: dict = {}
        for c in connections:
            pair_total[c["_q"][3]] = pair_total.get(c["_q"][3], 0) + c["publications"]
        connections.sort(key=lambda c: (-pair_total[c["_q"][3]], -c["publications"]))  # strongest pairs first
        if with_papers:
            n_papers = int(cfg.get("papers_per_connection", 3))

            async def papers(c: dict) -> None:
                src, dst, typ, _ = c["_q"]
                async with sem:
                    try:  # papers for this relation type, not every paper on the pair
                        c["example_papers"] = (await lit.papers(src, dst, typ, n=n_papers))["top"]
                    except Exception as exc:
                        warnings.append(
                            f"PubTator3 did not give example papers for {c['subject_id']} - {c['object_id']}: {exc}"
                        )

            await asyncio.gather(*(papers(c) for c in connections[: int(cfg.get("papers_for_top", 5))]))
        for c in connections:
            c.pop("_q", None)
        max_variants = int(cfg.get("max_variants", 3)) if int(cfg.get("links_per_variant", 3)) > 0 else 0
        variants = [t for t in covered if t.get("kind") == "variant"][: max(0, max_variants)]
        variant_links = await self._variant_links(lit, variants, known, warnings)
        warnings += [r["lookup_error"] for v in variant_links for r in v["links"] if r.get("lookup_error")]
        return {
            "entities": list(entities.values()),
            "connections": connections,
            "variant_links": variant_links,
            "not_mapped": not_mapped,
            "skipped_over_limit": skipped,
            "not_covered": [t["curie"] for t in uniq if t not in covered and not t.get("lookup_error")],
            "below_min_publications": weak,
            **({"warnings": warnings} if warnings else {}),
            "note": self.LITERATURE_NOTE,
        }

    async def literature_neighbours(
        self, curie: str, target_kind: str = "gene", relation: str | None = None, limit: int = 10
    ) -> dict:
        """One hop out from one term: the genes, diseases or chemicals the literature connects it to.

        Forward and backward at once: 'what does this chemical treat?' and 'what treats this disease?'
        are the same call with different arguments. Neighbours are mapped back to ontology IDs
        (NCBIGene, MONDO, ChEBI) where possible. One hop only: chaining hops runs through hubs (TNF,
        IL6, inflammation) and makes spurious paths, so let the caller chain them."""
        lit = self.sources.literature()
        if lit is None:
            return {"curie": curie, "neighbours": [], "note": "the pubtator source is not active"}
        if target_kind not in ("gene", "disease", "chemical"):
            return {"curie": curie, "error": "target_kind must be gene, disease or chemical"}
        [term] = await self._terms_for_ids([curie])
        curie = term["curie"]  # 'rs334' is dbSNP:rs334
        if term.get("lookup_error"):
            return {"curie": curie, "neighbours": [], "error": term["lookup_error"], "answered": False}
        e = await lit.entity_id(term) if term.get("kind") else None
        if not e:
            return {"curie": curie, "neighbours": [], "error": "no PubTator3 entity found for this term"}
        pid = e["pubtator_id"]
        me = {**e, "kind": term["kind"], "curies": [curie], "labels": [term.get("label") or e["name"]]}
        cfg = self.store.config.get("literature") or {}
        min_pubs = int(cfg.get("min_publications", 3))
        best: dict[tuple, dict] = {}
        for r in await lit.relations(pid, target_kind, relation):
            other = r.get("target") if r.get("source") == pid else r.get("source")
            if not other or other == pid:
                continue
            typ, n = r.get("type") or "associate", int(r.get("publications") or 0)
            key = (other, typ) if typ in self.SYMMETRIC else (other, typ, r.get("source") == pid)
            if n >= min_pubs and (key not in best or n > best[key]["n"]):
                best[key] = {"other": other, "typ": typ, "n": n, "outgoing": r.get("source") == pid}
        top = sorted(best.values(), key=lambda x: -x["n"])[: max(1, min(int(limit), 50))]

        async def one(x: dict) -> dict:
            ref = await self._from_pubtator(lit, x["other"])
            other = {
                "name": ref["name"],
                "kind": ref["kind"],
                "curies": [ref["curie"]] if ref.get("curie") else [],
                "labels": [ref.get("label") or ref["name"]],
            }
            c = self._connection(x["typ"], x["n"], me if x["outgoing"] else other, other if x["outgoing"] else me)
            return {**c, "neighbour": ref}

        neighbours = list(await asyncio.gather(*(one(x) for x in top)))
        failed = [n["neighbour"]["lookup_error"] for n in neighbours if n["neighbour"].get("lookup_error")]
        return {
            "curie": curie,
            "label": term.get("label"),
            "pubtator_id": pid,
            "target_kind": target_kind,
            "relation": relation,
            "neighbours": neighbours,
            **({"warnings": failed} if failed else {}),
            "note": self.LITERATURE_NOTE,
        }

    async def _from_pubtator(self, lit, pubtator_id: str) -> dict:
        """A PubTator entity -> the ontology ID this project uses (NCBIGene, MONDO, ChEBI), when one is found."""
        try:
            ref = await lit.resolve(pubtator_id)
        except Exception as exc:
            return {
                "pubtator_id": pubtator_id,
                "kind": "",
                "name": pubtator_id.split("_", 1)[-1].replace("_", " "),
                "lookup_error": f"PubTator3 could not say what {pubtator_id} is ({type(exc).__name__})",
            }
        db, db_id, kind = ref.get("db"), ref.get("db_id") or "", ref["kind"]
        try:
            if kind == "gene":  # symbol-keyed: the human gene of that symbol, else the mouse one
                hits = [
                    h
                    for h in await self.genes.search(ref["name"])
                    if h.label.split(" (")[0].lower() == ref["name"].lower()
                ]
                if hits:
                    ref.update(curie=hits[0].curie, label=hits[0].label)
            elif (
                db == "ncbi_mesh"
                and kind == "disease"
                and isinstance(md := self.sources.adapter("mydisease"), MyDiseaseAdapter)
            ):
                if (c := await md.mondo_for_xref("mesh", db_id)) is not None:
                    ref.update(curie=c.curie, label=c.label)
            elif (
                db == "ncbi_mesh"
                and kind == "chemical"
                and isinstance(mc := self.sources.adapter("mychem"), MyChemAdapter)
                and (c := await mc.chebi_for_mesh(db_id, ref["name"])) is not None
            ):
                ref.update(curie=c.curie, label=c.label)
        except Exception as exc:  # the name is shown, without an ID: not the same as having none
            by = {"gene": "mygene", "disease": "mydisease", "chemical": "mychem"}.get(kind, "pubtator")
            ref["lookup_error"] = f"{by}: the ID of {ref['name']} could not be looked up ({type(exc).__name__})"
        if db == "ncbi_mesh" and db_id:
            ref["mesh"] = db_id
        return ref

    # Prefixes Monarch keys its records by. Genes are found through their HGNC (human) or MGI (mouse) code.
    MONARCH_PREFIXES = frozenset({"MONDO", "HP", "MP", "ZP"})

    async def add_monarch(self, ann, systems: dict, gaps: list[FailedLookup]) -> None:
        """Add codes and linked terms from the Monarch Initiative knowledge graph to one annotation.

        A disease is looked up by its MONDO ID (its own, or the one it maps to); a gene by its HGNC or MGI
        code, which gives the MONDO diseases it causes. Monarch being down never breaks an analysis: it is
        added to `gaps`, so that the run can say what is missing."""
        mon = self.sources.adapter("monarch")
        if mon is None or not hasattr(mon, "entity") or not ann.curie:
            return
        prefix = ann.curie.split(":")[0].upper()
        if prefix in self.MONARCH_PREFIXES:
            key = ann.curie
        elif ann.codes.get("MONDO"):
            key = f"MONDO:{ann.codes['MONDO'][0]}"
        elif ann.codes.get("HGNC"):
            key = f"HGNC:{ann.codes['HGNC'][0]}"
        elif ann.codes.get("MGI"):
            key = f"MGI:{ann.codes['MGI'][0]}"
        else:
            return
        try:
            rec = await mon.entity(key)
        except Exception as exc:
            gaps.append(_failed("monarch", "codes and links", ann.curie, exc, "codes and curated links may be missing"))
            return
        if not rec:
            return
        added = False
        for system, values in codes_from_xrefs([key, *rec["xrefs"]], systems).items():
            have = ann.codes.setdefault(system, [])
            new = [v for v in values if v not in have]
            have.extend(new)
            added = added or bool(new)
        ann.related = rec["related"][:25] + [r for r in ann.related if r.get("source") != "monarch"]
        if (added or rec["related"]) and "monarch" not in ann.sources:
            ann.sources.append("monarch")

    async def add_curated(self, ann, gaps: list[FailedLookup]) -> None:
        """Curated links for a disease from published Monarch tables: medical actions from MAxO annotations
        (treatments and diagnostics, with the phenotype targeted and a PMID) and its DisMech mechanism page. For a
        disease, cell type, phenotype or chemical, the GO terms core to its curated gene sets (genesets).
        A table that cannot be had is added to `gaps`."""
        if not ann.curie:
            return
        if ann.kind != "disease":
            if ann.kind in ("cell_type", "phenotype", "chemical"):
                await self._add_gene_sets(ann, ann.curie, gaps)
            return
        mondo = (
            ann.curie
            if ann.curie.startswith("MONDO:")
            else (f"MONDO:{ann.codes['MONDO'][0]}" if ann.codes.get("MONDO") else None)
        )
        if not mondo:
            return

        async def safe(source_id: str, lost: str):
            adapter = self.sources.adapter(source_id)
            if adapter is None or not hasattr(adapter, "for_disease"):
                return None
            try:
                return await adapter.for_disease(mondo)
            except Exception as exc:  # a curated file being unreachable never breaks an analysis
                gaps.append(_failed(source_id, "curated links", ann.curie, exc, f"{lost} may be missing"))
                return None

        actions, mechanism = await asyncio.gather(
            safe("maxo_annotations", "curated treatments and diagnostics"), safe("dismech", "the mechanism page")
        )
        extra = [x for x in [*(actions or [])[:15], *([mechanism] if mechanism else [])] if x not in ann.related]
        if extra:
            ann.related = [*ann.related, *extra]
            for src in {x["source"] for x in extra}:
                if src not in ann.sources:
                    ann.sources.append(src)
        await self._add_gene_sets(ann, mondo, gaps)

    async def _add_gene_sets(self, ann, curie: str, gaps: list[FailedLookup]) -> None:
        adapter = self.sources.adapter("genesets")
        if not isinstance(adapter, GeneSetsAdapter):
            return
        try:
            found = await adapter.for_term(curie)
        except Exception as exc:
            lost = "the processes of its curated gene sets may be missing"
            gaps.append(_failed("genesets", "curated links", ann.curie, exc, lost))
            return
        ann.related = [*(r for r in ann.related if r.get("source") != "genesets"), *found]
        if found and "genesets" not in ann.sources:
            ann.sources.append("genesets")

    async def _terms_for_ids(self, curies: list[str]) -> list[dict]:
        """Bare IDs -> the term dicts the literature code needs: label, kind, synonyms and codes."""
        kinds = {
            "ncbigene": "gene",
            "mondo": "disease",
            "doid": "disease",
            "orphanet": "disease",
            "omim": "disease",
            "hp": "phenotype",
            "mp": "phenotype",
            "chebi": "chemical",
        }
        systems = self.store.config.get("code_systems") or {}

        async def one(c: str) -> dict:
            if rs := rs_number(c):  # its gene is for the label only: PubTator is asked by the rs number
                label = rs
                with contextlib.suppress(Exception):
                    hits = await self.sources.adapter("myvariant").search(rs, "other", 1)
                    label = next((h.label for h in hits if rs_number(h.curie) == rs), rs)
                return {"curie": f"dbSNP:{rs}", "label": label, "ontology": "dbsnp", "kind": "variant"}
            try:
                t = await self.sources.resolve(c)
            except Exception as exc:  # not the same as an ID of a kind PubTator does not have
                return {
                    "curie": c,
                    "lookup_error": f"{self._lookup_source(c)}: {c} could not be looked up ({type(exc).__name__})",
                }
            if t is None:
                return {"curie": c}
            onto = (t.ontology or c.split(":")[0]).lower()
            return {
                "curie": c,
                "label": t.label,
                "ontology": onto,
                "kind": kinds.get(onto, ""),
                "synonyms": list(getattr(t, "synonyms", None) or []),
                "codes": codes_from_xrefs([c, *(t.xrefs or [])], systems),
            }

        return list(await asyncio.gather(*(one(c) for c in curies)))

    async def literature_for_ids(self, curies: list[str]) -> dict:
        """literature_connections for bare IDs: look each up, work out its kind and codes, then connect."""
        return await self.literature_connections(await self._terms_for_ids(curies))

    async def what_does_this_refer_to(self, text: str, focus: str | None = None) -> dict:
        """The front door: what disease / function / gene / tissue / chemical / code does this text refer to?

        With a server-side brain, the whole pipeline runs and the answer comes back grouped by category,
        with medical codes, identifiers found in the text and connections in the literature. Without one,
        it returns everything the calling AI needs to answer it itself."""
        if self.brain is not None:
            res = await self.analyze(text, focus=focus)
            return {
                "answer": res.references(),
                "summary": res.summary,
                "function": res.function,
                "mechanism": res.mechanism,
                "why": res.why,
                "connections": [r.model_dump() for r in res.relations],
                "literature_connections": res.literature_connections,
                "variant_links": res.variant_links,
                "run_id": res.run_id,
                "status": res.status,
                "review_reasons": res.review_reasons,
                "incomplete": res.incomplete,
                "failed_sources": res.failed_sources,
                "failed_lookups": [f.model_dump() for f in res.failed_lookups],
                "source_organism": res.source_organism,
                "notes": res.notes,
            }
        text = text.strip()  # as a run stores it, and as scan_many keys it
        kept_only = not (self.store.config.get("literature") or {}).get("scan_in_analysis", True)
        scan_id = self.sources.start_scan(text, kept_only=kept_only) if self.sources.annotators_active() else None
        return {
            "mode": "client: you (the calling AI) do the reading; this server finds, checks and records",
            "identifiers_in_text": await self.identifiers.resolve(text),
            "context": self.learning_context(text),
            "outside_scan": (
                {"scan_id": scan_id, "how": "call get_scan_result(scan_id) for terms outside annotators found"}
                if scan_id
                else "no text annotator active"
            ),
            "steps": [
                "1. Read the text: what it is, what it does (function), how (mechanism), why, and the connection points.",
                "2. Say where the method's own material comes from (source_organisms for record_analysis): "
                "each organism its cells or tissue are taken from, with the words that say so, or [] when the text "
                "does not say. Not an organism the method replaces or only a reagent (an antibody) comes from. "
                "List every concept worth an ID - diseases, phenotypes, genes, functions/processes, pathways, "
                "tissues/anatomy, cell types, cell lines (kind cell_line: A549, HepG2), chemicals, organisms, assays - "
                "named or clearly implied.",
                "3. ground_terms with them; choose IDs only from the candidates. Use ask_source for hard ones.",
                "4. record_analysis: IDs are verified, medical codes (OMIM, ICD, MeSH, UMLS, SNOMED CT, ...) are added, "
                "and the answer comes back grouped by category under 'references'. When its status is 'unfinished', "
                "judge the terms in to_check again from their definitions and call record_check: the answer is not "
                "finished before that.",
                "5. Optionally find_literature_connections(run_id) for how the findings connect in PubMed.",
            ],
        }

    # ================================================================ the "plus": learning from use
    def learn_from(self, result: AnalysisResult, source: str, only: set[str] | None = None) -> list[str]:
        """Add confident mappings from an analysis to the learning dictionary (of these IDs only, if given).

        Only exact, high-confidence, verified mappings of phrases actually in the text are learned,
        and only when the phrase is a new way of saying the term (not just its label, which search
        already finds). Learned entries are weak priors until a person confirms or rejects them.
        An abbreviation is not learned: it means something else in the next text (see holds_elsewhere).
        """
        learning = self.store.config.get("learning", {}) or {}
        if not learning.get("auto_learn", True):
            return []
        min_conf = float(learning.get("min_confidence", 0.85))
        flagged = " ".join(result.review_reasons)
        rows = []
        seen: set[tuple[str, str]] = set()
        for a in result.annotations:
            if not a.curie or f"'{a.mention}'" in flagged:  # anything flagged for review is not learned
                continue
            if a.curie in (result.awaiting_check or []) or (only is not None and a.curie not in only):
                continue  # not checked yet: learned when it is
            if a.counterpart_of or a._of_another_species:
                # The phrase means the text's species' gene. Learned for another species', it would come back
                # without the words that say so.
                continue
            # The phrase must be in the text to be learned from it. An outside annotator's agreement says the
            # term is in the text, not that these words are; and a phrase said across a list ('Th17
            # differentiation and response' for 'Th17 response') is supported, but is not the text's wording.
            named = a.text_support != "none" and (
                a.text_support not in ("annotator", "mention") or in_text(result.text, a.mention)
            )
            label = normalize(a.label.split(":")[0] if a.ontology == "ncbigene" else a.label) if a.label else ""
            # Every phrase of the text that was given this ID is learned on its own merits: the one the
            # annotation is named for, and each one listed under it (as it was itself chosen). The backward
            # check judged the term for all of them: unless it let the term stand, none of the others is learned.
            phrases = [(a.mention, a.match_type, a.implied, a.confidence, named)]
            if a.backward_check in (None, "exact"):
                phrases += [
                    (m.mention, m.match_type, m.implied, m.confidence, in_text(result.text, m.mention))
                    for m in a.other_mention_choices
                    if m.mention in a.other_mentions and f"'{m.mention}'" not in flagged
                ]
            for phrase, match_type, implied, confidence, in_the_text in phrases:
                if implied or match_type != "exact" or confidence < min_conf or not in_the_text:
                    continue
                if label and label == normalize(phrase):
                    continue
                if needs_a_person(phrase, a.kind, a.curie):
                    continue
                if (normalize(phrase), a.curie) in seen:  # the same words twice in one text count once
                    continue
                seen.add((normalize(phrase), a.curie))
                rows.append(
                    {
                        "phrase": phrase,
                        "curie": a.curie,
                        "status": "learned",
                        "source": source,
                        "kind": a.kind,
                        "label": a.label or "",
                        "note": f"from run {result.run_id}",
                    }
                )
        return [
            f"{e.phrase} -> {e.curie} ({e.status}, x{e.count})"
            for e, changed in self.store.upsert_entries(rows)
            if changed
        ]

    async def learn_term(
        self,
        phrase: str,
        curie: str,
        kind: str | None = None,
        note: str = "",
        status: str = "learned",
        source: str = "ai",
    ) -> dict:
        """Add one phrase -> ID entry to the dictionary after checking the ID exists."""
        if status == "learned" and needs_a_person(phrase, kind, curie):
            return {
                "error": f"'{phrase}' says only a short abbreviation, which can mean something else in another text, so only a "
                "person can teach it: if a person told you what it means, use refine_feedback (mention and "
                "correct_curie, no run_id); nothing learned"
            }
        try:
            term = await self.sources.resolve(curie)
        except Exception as exc:
            return {
                "error": f"could not check {curie} right now ({type(exc).__name__}); nothing learned, try again later"
            }
        if term is None:
            return {
                "error": f"{curie} was not found in its source (OLS, MyGene or the source that owns the prefix); nothing learned"
            }
        if term.obsolete:
            return {"error": f"{curie} is obsolete" + (f"; use {term.replaced_by}" if term.replaced_by else "")}
        label = term.label
        entry, changed = self.store.upsert_entry(
            phrase, curie, status, source=source, kind=kind, label=label, note=note
        )
        return {"entry": entry.model_dump(), "changed": changed}

    def lookup_phrase(self, phrase: str) -> list[dict]:
        """What the dictionary has for a phrase, saying of an entry that does not count why it does not."""
        none = {
            "effect": "none until a person confirms it: a short abbreviation can mean something else in another text"
        }
        return [e.model_dump() | ({} if holds_elsewhere(e) else none) for e in self.store.entries_for_phrase(phrase)]

    # ================================================================ refine route
    async def feedback(self, run_id: str | None, corrections: list[Correction]) -> dict:
        """A person's corrections. Each becomes a confirmed or rejected dictionary entry."""
        learned: dict[tuple, dict] = {}
        for last in (False, False, True):
            seen = self.store.get_run(run_id) if run_id else None
            if run_id and seen is None:
                raise KeyError(f"run {run_id} not found")
            run = seen.model_copy(deep=True) if seen else None
            out = await self._correct(run, corrections, learned)
            # The IDs were looked up meanwhile. When something else was saved to the run in that time (another
            # person's correction, its connections), the corrections are made again, on the run as it is now.
            if run is None or last or self.store.get_run(run.run_id) == seen:
                break
        if run:
            self.store.save_run(run)
        return out

    async def _correct(self, run: AnalysisResult | None, corrections: list[Correction], learned: dict) -> dict:
        """Make the corrections on `run` (a copy; it is not saved here). `learned` keeps what was put in the
        dictionary, so that corrections made again are learned once."""

        def reject(c: Correction, curie: str, kind: str | None) -> dict:
            key = (c.mention, curie, "rejected")
            if key not in learned:
                e, _ = self.store.upsert_entry(c.mention, curie, "rejected", "curator", kind, note=c.note)
                learned[key] = e.model_dump()
            return learned[key]

        had = {a.curie for a in run.annotations if a.curie} if run else set()
        recorded, problems = [], []
        undone: list[str] = []  # review reasons: the corrections that could not be made
        threshold = float(self.store.config.get("review_threshold", 0.6))
        for c in corrections:
            kind = c.kind
            ann = host = None
            if run:
                said = c.mention.lower()
                ann = next((a for a in run.annotations if a.mention.lower() == said), None)
                if ann is None:
                    # The phrase may be listed under another phrase that was given the same ID.
                    host = next((a for a in run.annotations if said in map(str.lower, a.other_mentions)), None)
                    if host is not None:
                        kind = kind or host.kind
                        if not ((c.correct_curie and c.correct_curie != host.curie) or c.wrong_curie == host.curie):
                            host = None  # the correction agrees with the ID the phrase shares: nothing to split
                kind = kind or (ann.kind if ann else None)
            if c.wrong_curie:
                recorded.append(reject(c, c.wrong_curie, kind))
            res: dict = {}
            if c.correct_curie:
                key = (c.mention, c.correct_curie, "confirmed")
                res = learned.get(key) or await self.learn_term(
                    c.mention, c.correct_curie, kind, c.note, status="confirmed", source="curator"
                )
                learned[key] = res
                if "error" in res:
                    problems.append(res["error"])
                    undone.append(f"'{c.mention}': the correction to {c.correct_curie} was not made: {res['error']}")
            if "entry" in res:
                recorded.append(res["entry"])
                if host is not None:
                    ann = _own_annotation(run, host, c.mention)
                if ann is not None:
                    if ann.curie and ann.curie != c.correct_curie and not c.wrong_curie:
                        reject(c, ann.curie, kind)
                    if ann.curie != c.correct_curie:
                        _leave_the_others(run, ann, threshold)
                    old, pairs = ann.curie, ann.counterpart_of
                    if old != c.correct_curie or ann.id_check != "valid":
                        await self._give_id(run, ann, c.correct_curie, c.kind)
                    ann.match_type, ann.confidence = "exact", 1.0
                    if pairs and old != ann.curie:  # what was said of the ID it had; the new one may be one too
                        _drop_counterpart(run, ann, old)
                        taxa = {int(p.taxon.split(":")[1]) for p in pairs}
                        ann.counterpart_of = (await self.sources.counterparts([ann.curie], taxa))[0].get(ann.curie, [])
                        if ann.counterpart_of:
                            await self._other_counterparts([ann], None)
                            searched = str(self.store.config.get("gene_species", "human,mouse"))
                            run.notes.append(_counterpart_note(ann, searched))
                    ann.rationale = f"[curator] {c.note}".strip()
                elif run:
                    await self._add_missed(run, c, kind)
            elif c.wrong_curie and (ann is not None or host is not None):
                if (host or ann).curie != c.wrong_curie:
                    continue
                if host is not None:
                    ann = _own_annotation(run, host, c.mention)
                _leave_the_others(run, ann, threshold)
                _take_id(ann)
                _drop_counterpart(run, ann, c.wrong_curie)
                ann.rationale = f"[curator rejected {c.wrong_curie}] {c.note}".strip()
        if run:
            _refresh_line_sources(run)
            _forget_failures(run)
            _drop_connections(run, had)
            if undone:  # the person said what is wrong, and it still is: the run stays in the queue, and says so
                run.status = "needs_review"
                run.review_reasons = list(dict.fromkeys([*run.review_reasons, *undone]))
            else:
                run.status, run.review_reasons = "reviewed", []
            run.learned += self._settle_check(run)
        return {"recorded": recorded, "problems": problems, "run_status": run.status if run else None}

    async def _give_id(self, run: AnalysisResult, ann: Annotation, curie: str, kind: str | None) -> None:
        """Another ID for a term of a run, with the codes, links and checks any term gets: those it has are the
        old ID's. Or the same ID, which could not be checked before: then who found it still holds."""
        same = ann.model_copy() if ann.curie == curie else None
        if run.failed_lookups is not None:  # asked again now
            run.failed_lookups = [f for f in run.failed_lookups if f.about != curie or f.step not in TERM_STEPS]
        pick = {"mention": ann.mention, "kind": kind or ann.kind, "curie": curie, "confidence": 1.0}
        built = await self._built(run, pick | {"evidence": ann.evidence, "implied": ann.implied})
        _take_id(ann)
        new = next((a for a in built.annotations if a.curie), None)
        if new is None:  # it was there a moment ago, when it was learned
            ann.curie, ann.id_check = curie, "unverified"
            return
        for name in _CHECKED:
            setattr(ann, name, getattr(new, name))
        ann.sources = list(dict.fromkeys([*(same.sources if same else []), *new.sources]))
        ann.text_support = new.text_support
        found_outside = any(h.get("curie") == curie for h in run.outside_annotations)
        if new.text_support in BELOW_ANNOTATOR and (
            found_outside or (same is not None and same.text_support == "annotator")
        ):
            ann.text_support = "annotator"
        ann.alternatives = [x for x in ann.alternatives if x != ann.curie]

    async def _built(self, run: AnalysisResult, pick: dict) -> AnalysisResult:
        """One term a person gave for a run, looked up and checked; what did not answer is listed in the run."""
        built = await self._finalize(
            text=run.text,
            summary="",
            function="",
            mechanism="",
            why="",
            relations=[],
            picks=[pick | {"match_type": "exact"}],
            groundings=None,
            brain=run.brain,
            examples_used=[],
            whole=False,
        )
        _replace_failures(run, set(), built.failed_lookups or [])
        return built

    async def _add_missed(self, run: AnalysisResult, c: Correction, kind: str | None) -> None:
        """A person named a phrase the run does not have: add it, with the codes and checks any term gets. If
        the run has the term under other words, the phrase is listed with them."""
        curie, said = c.correct_curie or "", c.mention.lower()
        same = next((a for a in run.annotations if a.curie == curie), None)
        if same is not None:
            if said != same.mention.lower() and said not in map(str.lower, same.other_mentions):
                same.other_mentions.append(c.mention)
            return
        pick = {"mention": c.mention, "kind": kind or _kind_of_id(curie), "curie": curie, "confidence": 1.0}
        built = await self._built(run, pick | {"rationale": f"[curator] {c.note}".strip()})
        run.annotations += [a for a in built.annotations if a.curie]

    def confirm_run(self, run_id: str, note: str = "") -> dict:
        """A person says the whole run is right: every phrase that was given an ID becomes a confirmed entry,
        the ones listed under another phrase's annotation (same ID) included."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"run {run_id} not found")
        rows = [
            {
                "phrase": phrase,
                "curie": a.curie,
                "status": "confirmed",
                "source": "curator",
                "kind": a.kind,
                "label": a.label or "",
                "note": note,
            }
            for a in run.annotations
            if a.curie
            for phrase in (a.mention, *a.other_mentions)
            if phrase
        ]
        self.store.upsert_entries(rows)
        n = len(rows)
        run.status, run.review_reasons = "reviewed", []
        self._settle_check(run)
        self.store.save_run(run)
        return {"run_id": run_id, "confirmed": n}

    def review_entry(self, phrase: str, curie: str, verdict: str, note: str = "") -> dict:
        """Confirm or reject one dictionary entry (typically a 'learned' one)."""
        if verdict not in ("confirmed", "rejected"):
            return {"error": "verdict must be 'confirmed' or 'rejected'"}
        match = next(
            (
                e
                for e in self.store.entries_for_phrase(phrase)
                if e.curie == curie and normalize(e.phrase) == normalize(phrase)
            ),
            None,
        )
        if match is None:
            return {"error": f"no dictionary entry for '{phrase}' -> {curie}"}
        e, _ = self.store.upsert_entry(match.phrase, curie, verdict, "curator", match.kind, match.label, note)
        return {"entry": e.model_dump()}

    def promote_run(self, run_id: str, title: str, notes: str = "", tags: list[str] | None = None) -> Example:
        """Turn a (reviewed) run into a worked example the brain will learn from."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"run {run_id} not found")
        ex = Example(
            id=self.store.new_example_id(title),
            title=title,
            text=run.text,
            summary=run.summary,
            function=run.function,
            mechanism=run.mechanism,
            why=run.why,
            annotations=[
                ExpectedAnnotation(mention=a.mention, curie=a.curie, label=a.label or "", kind=a.kind)
                for a in run.annotations
                if a.curie
            ],
            notes=notes,
            tags=tags or [],
        )
        return self.store.save_example(ex)

    # ================================================================ validation and evaluation
    async def _hierarchy(self, curies: set[str]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        """Ancestors and parents from OLS, for telling a near miss (parent, child, sibling) from a wrong answer."""
        curies = {c for c in curies if not c.startswith("NCBIGene:") and ontology_for_curie(c)}

        async def both(c: str) -> tuple[str, set[str], set[str]]:
            try:
                a, p = await asyncio.gather(self.ols.ancestors(c), self.ols.parents(c))
            except Exception:
                a, p = set(), set()
            return c, a, p

        rows = await asyncio.gather(*(both(c) for c in curies))
        return {c: a for c, a, _ in rows}, {c: p for c, _, p in rows}

    async def score(self, example: Example, annotations: list[Annotation]) -> dict:
        """Score one answer to an example, with near misses worked out from the ontology hierarchy."""
        first = score_example(example, annotations)
        if not first["missed"] or not first["extra"]:
            return first
        ancestors, parents = await self._hierarchy(
            {m["curie"] for m in first["missed"]} | {e["curie"] for e in first["extra"]}
        )
        second = score_example(example, annotations, ancestors, parents)
        near = {n["chosen"] for n in second["near_misses"]}
        similarity = await self._similarity(
            [e["curie"] for e in second["extra"] if e["curie"] not in near], [m["curie"] for m in second["missed"]]
        )
        return score_example(example, annotations, ancestors, parents, similarity) if similarity else second

    async def _similarity(self, subjects: list[str], objects: list[str]) -> dict[tuple[str, str], float]:
        """Monarch semantic similarity (Jaccard over PHENIO) between chosen and expected terms; {} if unavailable."""
        mon = self.sources.adapter("monarch")
        if mon is None or not hasattr(mon, "semsim_compare"):
            return {}
        ok = mon.SEMSIM_PREFIXES
        subjects = [s for s in subjects if s.split(":")[0].upper() in ok]
        objects = [o for o in objects if o.split(":")[0].upper() in ok]
        out: dict[tuple[str, str], float] = {}
        for o in objects:  # one call per expected term, so each chosen term is scored against each one
            try:
                best = await mon.semsim_compare(subjects, [o])
            except Exception:
                return out
            for s, m in best.items():
                out[(s, o)] = m["score"]
        return out

    # ------------------------------------------------------------ consistency between the grounded terms
    async def check_consistency(self, run_id: str | None = None, curies: list[str] | None = None) -> dict:
        """Do the grounded terms agree with each other, by curated knowledge?
        - phenotypes vs disease: is each chosen phenotype, or a close one, among the disease's curated phenotypes
          in Monarch (semantic similarity over PHENIO)?
        - phenotypes vs gene: the same for genes (human genes for HP terms, mouse genes for MP terms).
        - best_fitting_diseases: for context, the diseases that fit the phenotypes best overall.
        - gene vs function: is each gene annotated to each chosen GO term or a more specific one (QuickGO)?
        - disease vs medical action: is the treatment curated for that disease (MAxO annotations)?
        Absence of a curated link is not evidence against: it may simply not be curated yet."""
        if run_id:
            run = self.store.get_run(run_id)
            if run is None:
                raise KeyError(f"unknown run: {run_id}")
            anns = [a for a in run.annotations if a.curie]
        else:
            ids = list(dict.fromkeys(curies or []))
            if not ids:
                raise ValueError("give a run_id or a list of IDs")
            terms = await self._terms_for_ids(ids)
            looked_up = await asyncio.gather(
                *(self.genes.get(c) for c in ids if c.startswith("NCBIGene:")), return_exceptions=True
            )
            gene_xrefs = {g.curie: g.xrefs for g in looked_up if g and not isinstance(g, BaseException)}
            anns = [
                Annotation(
                    mention=t.get("label") or t["curie"],
                    kind="other",
                    curie=t["curie"],
                    label=t.get("label"),
                    xrefs=gene_xrefs.get(t["curie"], []),
                )
                for t in terms
            ]
            for a in anns:  # the kind follows from the ID
                a.kind = _kind_of_id(a.curie or "")
        by = lambda pre: [a for a in anns if (a.curie or "").upper().startswith(pre)]  # noqa: E731
        hp, mp, mondo, go, maxo = by("HP:"), by("MP:"), by("MONDO:"), by("GO:"), by("MAXO:")
        genes = [a for a in anns if (a.curie or "").startswith("NCBIGene:")]
        mon, quickgo, maxo_ann = (self.sources.adapter(x) for x in ("monarch", "quickgo", "maxo_annotations"))
        notes: list[str] = []

        async def fit(termset: list[str], targets: list[Annotation], ids_of) -> list[dict]:
            """Each phenotype against the target's own curated phenotype profile (Monarch), by semantic similarity."""
            if not termset or not targets or mon is None:
                return []

            async def one(t: Annotation) -> dict:
                row = {"term": t.curie, "label": t.label}
                key = next(iter(ids_of(t)), None)
                try:
                    profile = await mon.phenotypes_of(key) if key else []
                    if not profile:
                        return {**row, "verdict": "no curated phenotypes to compare with"}
                    labels = {p["id"]: p["label"] for p in profile}
                    best = {p: {"match": p, "label": labels[p], "score": 1.0} for p in termset if p in labels}
                    rest, ids = [p for p in termset if p not in labels], list(labels)
                    if rest:  # the service compares at most ~150 terms per call; keep each phenotype's best
                        chunks = [ids[i : i + 150] for i in range(0, len(ids), 150)]
                        for part in await asyncio.gather(*(mon.semsim_compare(rest, c) for c in chunks)):
                            for p, b in part.items():
                                if p not in best or b["score"] > best[p]["score"]:
                                    best[p] = b
                except Exception as exc:
                    notes.append(f"Monarch unavailable for {t.curie} ({type(exc).__name__}); try again later")
                    return {**row, "verdict": "not checked"}
                matches = [
                    {
                        "phenotype": p,
                        "closest": b["match"],
                        "closest_label": b.get("label"),
                        "score": b["score"],
                        "match": "exact" if b["score"] >= 0.999 else "close" if b["score"] >= SIMILAR else "none",
                    }
                    for p in termset
                    for b in [best.get(p) or {"match": None, "label": None, "score": 0.0}]
                ]
                close = sum(m["match"] != "none" for m in matches)
                share = close / len(termset)
                return {
                    **row,
                    "via": key,
                    "curated_phenotypes": len(profile),
                    "phenotypes_matched": f"{close}/{len(termset)}",
                    "verdict": "fits" if share >= 2 / 3 else "partly fits" if share >= 1 / 3 else "fits poorly",
                    "matches": matches,
                }

            return list(await asyncio.gather(*(one(t) for t in targets)))

        def monarch_ids(g: Annotation) -> list[str]:
            return [x for x in g.xrefs if x.split(":")[0] in ("HGNC", "MGI")] or [g.curie or ""]

        async def alternatives() -> list[dict]:
            """For context: the diseases that best fit the phenotypes overall (many may fit generic ones)."""
            if len(hp) < 2 or mon is None or not mondo:
                return []
            try:
                ranked = await mon.semsim_search([a.curie for a in hp], "Human Diseases", 20)
                return [r for r in ranked if not r["label"].lower().startswith("obsolete")][:5]
            except Exception:
                return []

        human_genes = [g for g in genes if "(human)" in (g.label or "") or any(x.startswith("HGNC:") for x in g.xrefs)]
        mouse_genes = [g for g in genes if "(mouse)" in (g.label or "") or any(x.startswith("MGI:") for x in g.xrefs)]
        phen_disease, phen_human_gene, phen_mouse_gene, others = await asyncio.gather(
            fit([a.curie for a in hp], mondo, lambda t: [t.curie]),
            fit([a.curie for a in hp], human_genes, monarch_ids),
            fit([a.curie for a in mp], mouse_genes, monarch_ids),
            alternatives(),
        )

        async def claim(g: Annotation, t: Annotation) -> dict:
            acc = next((x for x in g.xrefs if x.startswith("UniProtKB:")), None)
            row = {"gene": g.curie, "gene_label": g.label, "go": t.curie, "go_label": t.label}
            if not acc or quickgo is None:
                return {**row, "verdict": "not checked", "why": "no UniProt accession" if not acc else "QuickGO off"}
            try:
                res = await quickgo.annotations(acc, t.curie)
            except Exception as exc:
                return {**row, "verdict": "not checked", "why": type(exc).__name__}
            verdict = (
                "curators say NOT"
                if res["negated"] and not res["positive"]
                else "annotated"
                if res["positive"]
                else "not annotated (not curated, or not true)"
            )
            return {**row, "verdict": verdict, "evidence": (res["positive"] or res["negated"])[:4]}

        pairs = [(g, t) for g in genes for t in go]
        if len(pairs) > 16:
            notes.append(f"Checked the first 16 of {len(pairs)} gene-function pairs.")
            pairs = pairs[:16]
        claims = list(await asyncio.gather(*(claim(g, t) for g, t in pairs)))

        treatments = []
        if maxo and mondo and maxo_ann is not None:
            for d in mondo:
                try:
                    curated = await maxo_ann.for_disease(d.curie)
                except Exception:
                    notes.append("MAxO annotations unavailable; try again later")
                    break
                known = {c["id"]: c for c in curated}
                for m in maxo:
                    c = known.get(m.curie)
                    treatments.append(
                        {
                            "disease": d.curie,
                            "action": m.curie,
                            "label": m.label,
                            "verdict": f"curated: {c['relation']}" if c else "not curated for this disease",
                            **({"reference": c["reference"], "for_phenotype": c["for_phenotype"]} if c else {}),
                        }
                    )
        if by("DOID:") and not mondo:
            notes.append("Disease Ontology (DOID) terms are not checked; crosswalk_term gives their MONDO ID.")
        if not (hp or mp):
            notes.append("No HP or MP phenotypes: phenotype fit not checked.")
        return {
            "phenotypes_vs_disease": phen_disease,
            "phenotypes_vs_gene": phen_human_gene + phen_mouse_gene,
            "best_fitting_diseases": others,
            "gene_function": claims,
            "medical_actions": treatments,
            "notes": notes,
            "how_to_read": "Curated knowledge, not proof. Each phenotype is compared with the disease's or gene's "
            f"curated phenotypes in Monarch (semantic similarity; 'close' is Jaccard >= {SIMILAR}). "
            "'fits poorly' or 'not annotated' can mean nobody has curated it yet; it is worth a "
            "second look at the phenotypes or at the disease chosen. best_fitting_diseases is "
            "context only: generic phenotypes fit many diseases.",
        }

    async def evaluate(self, example_ids: list[str] | None = None) -> dict:
        """Re-analyze each example (hiding it from itself) and score the answer: what must be found, what must
        not, and how near the misses were. Needs a server-side model; in client mode use get_test_cases and
        score_answer instead."""
        if self.brain is None:
            raise BrainUnavailable(
                "evaluate needs a server-side model. "
                + self._no_brain()
                + " In client mode, call get_test_cases and score_answer instead."
            )
        examples = [e for e in self.store.list_examples() if not example_ids or e.id in example_ids]

        async def one(ex: Example) -> dict:
            try:
                res = await self.analyze(ex.text, exclude_examples={ex.id}, save=False, light=True)
            except BrainError as exc:
                return {"example": ex.id, "error": str(exc)}
            return await self.score(ex, res.annotations)

        rows = []
        for ex in examples:  # one at a time: each analysis already makes many parallel lookups
            rows.append(await one(ex))
        threshold = float(self.store.config.get("review_threshold", 0.6))
        return {**summarize(rows, threshold), "brain": self.brain.name, "note": SCORING_NOTE, "per_example": rows}

    def test_cases(self, example_ids: list[str] | None = None) -> list[dict]:
        """The worked examples as questions only (no answers), for an AI to answer in client mode."""
        return [
            {"example_id": e.id, "title": e.title, "text": e.text}
            for e in self.store.list_examples()
            if not example_ids or e.id in example_ids
        ]

    async def score_answer(self, example_id: str, run_id: str | None = None, curies: list[str] | None = None) -> dict:
        """Score an answer to one example: a saved run (from record_analysis), or a plain list of IDs."""
        ex = self.store.get_example(example_id)
        if ex is None:
            raise KeyError(f"unknown example: {example_id}")
        if run_id:
            run = self.store.get_run(run_id)
            if run is None:
                raise KeyError(f"unknown run: {run_id}")
            annotations = run.annotations
        else:
            ids = list(dict.fromkeys(curies or []))

            async def term(c: str):
                try:
                    return await self.sources.resolve(c)
                except Exception:
                    return None

            annotations = []
            for c, t in zip(ids, await asyncio.gather(*(term(c) for c in ids)), strict=False):
                annotations.append(
                    Annotation(
                        mention=t.label if t else c,
                        kind="other",
                        curie=c,
                        label=t.label if t else None,
                        xrefs=list(t.xrefs) if t else [],
                    )
                )
        row = await self.score(ex, annotations)
        return {**row, "note": SCORING_NOTE}

    async def _read_back(self, chosen: list[Annotation], parents: bool = True) -> list[dict]:
        """Each chosen term as its ontology defines it: label, definition, synonyms, and its parents if asked."""

        async def explain(a: Annotation) -> dict:
            c = a.curie or ""
            term, lookup_error = None, None
            try:
                term = await (self.genes.get(c) if c.startswith("NCBIGene:") else self.sources.resolve(c))
            except Exception as exc:
                lookup_error = f"could not look it up ({type(exc).__name__}); try again later"
            above: set[str] = set()
            if parents and term is not None and not c.startswith("NCBIGene:"):
                with contextlib.suppress(Exception):
                    above = await self.ols.parents(c)

            async def parent_label(p: str) -> str:
                try:
                    pt = await self.ols.get_term(p)
                except Exception:
                    return p
                return f"{p} {pt.label}" if pt else p

            parent_labels = list(await asyncio.gather(*(parent_label(p) for p in sorted(above)[:6])))
            return {
                **({"lookup_error": lookup_error} if lookup_error else {}),
                "curie": c,
                "mention": a.mention,
                "other_mentions": a.other_mentions,
                "implied": a.implied,
                **({"counterpart_of": _pairs(a.counterpart_of)} if a.counterpart_of else {}),
                "label": term.label if term else a.label,
                "definition": term.definition if term else "",
                "synonyms": term.synonyms[:8] if term else [],
                "parents": parent_labels,
                "found": term is not None,
            }

        return list(await asyncio.gather(*(explain(a) for a in chosen)))

    async def _judge(self, text: str, terms: list[dict]) -> list[dict]:
        """The model's verdict on each term read back. Words it quotes that are not in the text count for
        nothing: that verdict becomes 'unsupported'."""
        report = await self.brain.check(text, terms)
        t = norm(text)
        out = []
        for v in report.verdicts:
            row = v.model_dump()
            quoted = _quoted(text, t, v.evidence_span)
            if v.evidence_span and not quoted:
                row["relation"], row["explanation"] = (
                    "unsupported",
                    (f"[the quoted words are not in the text] {v.explanation}"),
                )
            out.append(row)
        return out

    def _not_named(self, result: AnalysisResult, found_outside: Collection[str] = ()) -> list[Annotation]:
        """The chosen terms that rest on judgement alone: the text does not name them, no outside annotator
        found them, and no person has said that the phrase means the term."""

        def confirmed(a: Annotation) -> bool:
            entries = self.store.entries_for_phrase(a.mention, a.kind)
            return any(e.curie == a.curie and e.status == "confirmed" for e in entries)

        return [
            a
            for a in result.annotations
            if a.curie and a.text_support not in NAMED and a.curie not in found_outside and not confirmed(a)
        ]

    def _settle_check(self, run: AnalysisResult) -> list[str]:
        """What of a run the calling AI recorded still waits for its second check, as the run is now, and the
        status that follows. A term that no longer waits may be learned from; gives what was learned. Not in a run
        whose check was never asked for."""
        learned: list[str] = []
        if run.awaiting_check is not None:
            waited = set(run.awaiting_check)
            found_outside = {h.get("curie") for h in run.outside_annotations}
            asked = run.status != "reviewed" and self.store.config.get("check_unnamed_terms", True)
            unnamed = self._not_named(run, found_outside) if asked else []
            run.awaiting_check = _ids(a for a in unnamed if a.backward_check is None)
            run.notes = [n for n in run.notes if UNNAMED_NOTE not in n]
            run.notes += _unnamed_note(run.awaiting_check, held=True)
            if run.status != "reviewed" and (done := waited - set(run.awaiting_check)):
                learned = self.learn_from(run, source="ai", only=done)
        elif any(UNNAMED_NOTE in n for n in run.notes):  # recorded before 0.3.12: said as it is now, and not held
            run.notes = [n for n in run.notes if UNNAMED_NOTE not in n]
            run.notes += _unnamed_note(_ids(a for a in run.annotations if a.text_support not in NAMED), held=False)
        if run.status != "reviewed":
            run.status = "needs_review" if run.review_reasons else "unfinished" if run.awaiting_check else "auto"
        return learned

    async def to_check(self, run: AnalysisResult) -> dict:
        """What the calling AI needs to finish a run it recorded: the terms that wait for their check, read back
        from their ontology. Empty when none does. A term whose source did not answer is left out: there is no
        definition to judge it by until the lookup is asked again."""
        awaited = run.awaiting_check or []
        waiting = [a for a in run.annotations if a.curie in awaited and a.id_check != "unverified"]
        if not waiting:
            return {}
        return {"next": CHECK_NEXT, "to_check": await self._read_back(waiting, parents=False)}

    def record_check(self, run_id: str, verdicts: list[SupportVerdict]) -> dict:
        """The calling AI's verdicts on terms of a run it recorded. One that fails lowers the confidence and sends
        the run to review, as the server's own check does, and stands: a later one does not replace it. A verdict
        in favour of a term that is not implied must quote the text. The run is finished when none is missing."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"run {run_id} not found")
        folded = norm(run.text)
        taken: list[str] = []
        not_taken: list[dict] = []
        for v in verdicts:
            curie = v.curie.strip()
            terms = [a for a in run.annotations if (a.curie or "").casefold() == curie.casefold()]
            for_it = v.relation in ("exact", "broader")
            why = ""
            if run.status == "reviewed":
                why = "a person has reviewed this run"
            elif not terms:
                why = "the run does not have this ID"
            elif any(a.backward_check for a in terms):
                why = f"it has a verdict already ({terms[0].backward_check})"
            elif any(a.id_check == "unverified" for a in terms):
                why = "its source did not answer, so there is no definition to judge by: retry_failed_lookups first"
            elif v.evidence_span and not _quoted(run.text, folded, v.evidence_span):
                why = "the words in evidence_span are not in the text"
            elif for_it and not v.evidence_span and not all(a.implied for a in terms):
                why = "give the words of the text that say it in evidence_span, or answer unsupported"
            if why:
                not_taken.append({"curie": curie, "why": why})
                continue
            for a in terms:
                _take_verdict(run, a, v.relation, v.explanation)
                taken.append(a.curie or "")
        run.learned += self._settle_check(run)
        self.store.save_run(run)
        return {
            "run_id": run_id,
            "status": run.status,
            "taken": taken,
            "not_taken": not_taken,
            "awaiting_check": run.awaiting_check or [],
            "review_reasons": run.review_reasons,
        }

    async def _check_unnamed(self, result: AnalysisResult, found_outside: set[str] = frozenset()) -> None:
        """A second, independent look at the terms that rest on the model's judgement alone.

        A model's confidence in its own choice does not tell a right term from a wrong one. What the text
        itself says does: when a term's label or a synonym is in the text, or an outside annotator found the
        term there, the choice has support the model did not supply. The other terms (the text does not name
        them) are read back from their ontology definitions and judged against the text in a new call, which
        sees the definition and not the reasoning that chose the term. 'exact' lets a term stand; 'broader'
        is recorded as that; 'narrower', 'related' and 'unsupported' send the run to review and cap the
        confidence. One model call per analysis, and none when every term is named.

        It runs alongside the slow text scan, so it cannot know what that scan will find: a term the scan
        finds later may have been checked already, and a check that failed it still sends the run to review."""
        if self.brain is None or not self.store.config.get("check_unnamed_terms", True):
            return

        unnamed = [a for a in self._not_named(result, found_outside) if a.id_check != "unverified"]
        if not unnamed:
            return
        if len(unnamed) > CHECK_LIMIT:
            rest = unnamed[CHECK_LIMIT:]
            unnamed = unnamed[:CHECK_LIMIT]
            result.notes.append(
                f"the backward check reads back at most {CHECK_LIMIT} terms a run; {len(rest)} more that the "
                f"text does not name were not checked ({', '.join(a.curie or '' for a in rest)})"
            )
        raw = self.store.config.get("check_timeout_seconds") or 0
        try:
            limit = 0.0 if isinstance(raw, bool) else float(raw)  # 'true' is not a number of seconds
        except TypeError, ValueError:
            limit = 0.0
        try:
            judging = self._judge(result.text, await self._read_back(unnamed, parents=False))
            verdicts = await (asyncio.wait_for(judging, limit) if limit > 0 else judging)
        except Exception as exc:  # the answer stands without the second look, and says so
            if isinstance(exc, TimeoutError) and limit > 0:
                why = f"the model did not answer within {limit:g} s, check_timeout_seconds in config.yaml"
            elif isinstance(exc, BrainTimeout):
                why = "the model did not answer within its time limit"
            else:
                why = type(exc).__name__
            result.notes.append(
                f"the backward check of {len(unnamed)} term(s) the text does not name could not be run "
                f"({why}); their confidence is the model's own and was not checked"
            )
            return
        said = {str(v["curie"]).strip().casefold(): v for v in verdicts}
        skipped = []
        for a in unnamed:
            v = said.get((a.curie or "").casefold())
            if v is None:
                skipped.append(a.curie)
                continue
            _take_verdict(result, a, v["relation"], v["explanation"])
        if skipped:
            result.notes.append(
                f"the backward check gave no verdict for {len(skipped)} term(s) ({', '.join(skipped[:8])}); "
                "their confidence is the model's own and was not checked"
            )

    def _take_judged(self, run_id: str, verdicts: list[SupportVerdict]) -> None:
        """The server model's verdicts (its quotes are checked already), into the run as it is now."""
        run = self.store.get_run(run_id)
        if run is None or run.status == "reviewed":
            return
        for v in verdicts:
            for a in run.annotations:
                same = (a.curie or "").casefold() == v.curie.strip().casefold()
                if same and a.backward_check is None and a.id_check != "unverified":
                    _take_verdict(run, a, v.relation, v.explanation)
        run.learned += self._settle_check(run)
        self.store.save_run(run)

    async def check_support(
        self, run_id: str | None = None, text: str | None = None, curies: list[str] | None = None
    ) -> dict:
        """The backward check: read each chosen term back from its ontology (label, definition, synonyms,
        parents) and ask whether the text really says that. A server-side model judges it; in client mode the
        terms come back for the calling AI to judge."""
        run = None
        if run_id:
            run = self.store.get_run(run_id)
            if run is None:
                raise KeyError(f"unknown run: {run_id}")
            text = run.text
            chosen = [a for a in run.annotations if a.curie]
            if not chosen:  # an empty list of verdicts would look like a run that passed
                return {
                    "text": text,
                    "terms": [],
                    "checked_by": None,
                    "possibly_missed": run.possibly_missed,
                    "note": "No term of this run has an ID, so there is nothing to read back. Read the text again: "
                    "possibly_missed lists what the text annotators found. Add a term that was missed with "
                    "refine_feedback (mention and correct_curie); if the text names none, confirm the run.",
                }
        else:
            if not text or not curies:
                raise ValueError("give a run_id, or a text and the IDs chosen for it")
            chosen = [Annotation(mention="", kind="other", curie=c) for c in dict.fromkeys(curies)]

        terms = await self._read_back(chosen)
        waiting = (run.awaiting_check or []) if run else []
        if self.brain is None:
            return {
                "text": text,
                "terms": terms,
                "checked_by": None,
                **({"awaiting_check": waiting} if waiting else {}),
                "instructions": "Judge each term yourself: does the text say this, given the definition? Answer exact, "
                "broader, narrower, related or unsupported, quoting the words that support it. "
                + (
                    "Then give the verdicts of those in awaiting_check to record_check (run_id, verdicts): the run is "
                    "unfinished until you do."
                    if waiting
                    else "Send any wrong one back with refine_feedback (or propose_change)."
                ),
            }
        out = await self._judge(text or "", terms)
        if run_id and waiting:
            asked = {w.casefold() for w in waiting}
            mine = [SupportVerdict.model_validate(v) for v in out if v["curie"].strip().casefold() in asked]
            self._take_judged(run_id, mine)
        flagged = [r for r in out if r["relation"] != "exact"]
        return {
            "text": text,
            "terms": terms,
            "verdicts": out,
            "flagged": flagged,
            "checked_by": self.brain.name,
            "note": "A model's judgement: treat 'flagged' as things to look at, not as errors. Quoted evidence "
            "is checked word for word against the text.",
        }


def _quoted(text: str, folded: str, words: str) -> bool:
    """Are these words in the text, side by side or across a list? `folded`: norm(text)."""
    return f" {norm(words)} " in f" {folded} " or across_a_list(text, words)


def _take_verdict(run: AnalysisResult, a: Annotation, relation: str, explanation: str) -> None:
    """What the second look at a term said: 'exact' lets it stand, 'broader' is recorded as that, and any other
    lowers its confidence and is a reason for review."""
    a.backward_check = relation
    if relation == "broader" and a.match_type == "exact":
        a.match_type = "broader"
    if relation in CHECK_FLAGS:
        words, cap = CHECK_FLAGS[relation]
        if a.confidence > cap:
            a.model_confidence = a.confidence if a.model_confidence is None else a.model_confidence
            a.confidence = cap
        run.review_reasons.append(
            f"'{a.mention}' -> {a.curie}: {READ_BACK}, the term {words} ({explanation.strip().rstrip('.')})"
        )


def _as_itself(host: Annotation, mention: str) -> dict:
    """What a phrase listed under `host` shows in an annotation of its own: the match type, confidence,
    support and reason it was itself chosen with, not its host's. A run saved before these were kept has
    none, and the phrase then shows its host's."""
    # The phrase as it is written first; a curator may have typed it in other letters.
    own = next((c for c in host.other_mention_choices if c.mention == mention), None) or next(
        (c for c in host.other_mention_choices if c.mention.lower() == mention.lower()), None
    )
    if own is None:
        return {}
    values = own.model_dump(exclude={"mention"}) | {"model_confidence": None}
    # An outside annotator found the ID in the text, which holds for every phrase given it.
    if host.text_support == "annotator" and not own.implied and _strength(host) < _strength(own):
        values["text_support"] = "annotator"
    # The backward check judged the term for every phrase it was chosen for.
    if host.backward_check == "broader" and own.match_type == "exact":
        values["match_type"] = "broader"
    if host.backward_check in CHECK_FLAGS and own.confidence > CHECK_FLAGS[host.backward_check][1]:
        values |= {"model_confidence": own.confidence, "confidence": CHECK_FLAGS[host.backward_check][1]}
    return values


def _leave_the_others(run: AnalysisResult, ann: Annotation, threshold: float = 0.0) -> None:
    """Before a phrase's ID is changed or taken away: the phrases listed under it were given the ID it had,
    not the one it gets. They keep it, in an annotation of their own, named for the strongest of them."""
    if not ann.curie or not ann.other_mentions:
        return
    chosen = {c.mention: c for c in ann.other_mention_choices}
    weakest = (len(SUPPORT_ORDER), True, True, 0.0)  # a phrase of an older run, with nothing kept about it
    first, *rest = sorted(ann.other_mentions, key=lambda m: _strength(chosen[m], threshold) if m in chosen else weakest)
    update = {
        "mention": first,
        "other_mentions": rest,
        "other_mention_choices": [c for c in ann.other_mention_choices if c.mention in rest],
    }
    run.annotations.append(ann.model_copy(update=update | _as_itself(ann, first), deep=True))
    ann.other_mentions, ann.other_mention_choices = [], []


def _take_id(ann: Annotation) -> None:
    """A phrase without its ID, and without all that was said of that ID."""
    ann.curie = ann.label = ann.label_given = ann.ontology = ann.id_check = ann.text_support = None
    ann.model_confidence = ann.backward_check = None
    ann.match_type, ann.confidence = "none", 0.0
    ann.xrefs, ann.codes, ann.related, ann.sources = [], {}, [], []


def _forget_failures(run: AnalysisResult) -> None:
    """Lookups about an ID the run no longer has are not missed any more."""
    if run.failed_lookups is None:
        return
    have = {a.curie for a in run.annotations if a.curie}
    run.failed_lookups = [f for f in run.failed_lookups if f.step not in TERM_STEPS or f.about in have]
    _settle(run)


def _drop_counterpart(run: AnalysisResult, ann: Annotation, curie: str | None) -> None:
    """The gene that was the counterpart of the text's own is no longer the annotation's: nor is what was said of it."""
    ann.counterpart_of, ann.other_counterparts = [], []
    run.notes = [n for n in run.notes if not n.startswith(f"'{ann.mention}' -> {curie} is the ")]


def _own_annotation(run: AnalysisResult, host: Annotation, mention: str) -> Annotation:
    """Give a phrase that was listed under another phrase's annotation (same ID) one of its own, so a
    correction for it changes it alone."""
    update = {"mention": mention, "other_mentions": [], "other_mention_choices": []} | _as_itself(host, mention)
    host.other_mentions = [m for m in host.other_mentions if m.lower() != mention.lower()]
    host.other_mention_choices = [c for c in host.other_mention_choices if c.mention.lower() != mention.lower()]
    own = host.model_copy(update=update, deep=True)
    run.annotations.append(own)
    return own


def _strength(a: Annotation | ListedPhrase, threshold: float = 0.0) -> tuple:
    """Smaller is stronger: better supported by the text, then named and not implied, then an exact match the
    model was sure enough of to pass review, then the more confident."""
    sure_and_exact = a.match_type == "exact" and a.confidence >= threshold
    return (SUPPORT_ORDER.index(a.text_support or "none"), a.implied, not sure_and_exact, -a.confidence)


def _merge_same_id(annotations: list[Annotation], notes: list[str], threshold: float = 0.0) -> list[Annotation]:
    """One annotation per ID. When two phrases of a text were given the same ID, the better supported one
    stays (then the one named in the text, then an exact match the model was sure enough of to pass review
    before a broader one, then the more confident) and lists the other's words."""
    kept: dict[str, int] = {}
    out: list[Annotation] = []

    def strength(a: Annotation | ListedPhrase) -> tuple:
        return _strength(a, threshold)

    for a in annotations:
        if not a.curie or a.curie not in kept:
            if a.curie:
                kept[a.curie] = len(out)
            out.append(a)
            continue
        i = kept[a.curie]
        winner, other = (a, out[i]) if strength(a) < strength(out[i]) else (out[i], a)
        words = [other.mention, *other.other_mentions, *winner.other_mentions]
        winner.other_mentions = [w for w in dict.fromkeys(words) if w and norm(w) != norm(winner.mention)]
        chosen = ListedPhrase(
            mention=other.mention,
            match_type=other.match_type,
            implied=other.implied,
            confidence=other.confidence,
            text_support=other.text_support,
            rationale=other.rationale,
            evidence=other.evidence,
        )
        # One for each phrase now listed. The same words given this ID twice keep the stronger of the two,
        # whichever came first.
        choices: dict[str, ListedPhrase] = {}
        for c in [*winner.other_mention_choices, *other.other_mention_choices, chosen]:
            if c.mention in winner.other_mentions and (
                c.mention not in choices or strength(c) < strength(choices[c.mention])
            ):
                choices[c.mention] = c
        winner.other_mention_choices = list(choices.values())
        out[i] = winner
        if norm(winner.mention) != norm(other.mention):
            notes.append(f"'{winner.mention}' and '{other.mention}' were both grounded to {a.curie}; it is listed once")
    return out


NO_DECISION = "no decision returned"  # the rationale of a mention the model's answer did not cover
CHECK_LIMIT = 30  # terms read back in one backward check
# What a backward check that does not let a term stand says of it, and the most confidence it may keep.
CHECK_FLAGS = {
    "narrower": ("says more than the text does", 0.5),
    "related": ("is a related but different concept", 0.3),
    "unsupported": ("is not what the text says", 0.3),
}


SCAN_NOTE = "slow text scan:"  # how a run's notes speak of the outside scan
CONNECT_NOTE = "literature connections:"  # ... of connections PubTator3 did not answer for
GAP_NOTE = "lookup failed:"  # ... of an extra whose source did not answer
AGAIN = {"search", "helper search", "shorter-phrase search", "counterparts"}  # redone only by analyzing again
_LOST = {"counterparts": "whether the gene is the counterpart of the text's own is not known"}
NOTED = {  # the failures a 'lookup failed:' note says; the others have a review reason or a note of their own
    "helper search",
    "shorter-phrase search",
    "equivalent IDs",
    "codes and links",
    "curated links",
    "kind check",
    "ID in text",
    "source organism",
    "text annotator",
}
PHRASES = {"helper search", "shorter-phrase search", "source organism"}  # about a phrase: quoted in a note
MAKE_INCOMPLETE = {"search", "id check", "ID in text"}
TERM_STEPS = {"id check", "kind check", "equivalent IDs", "codes and links", "curated links"}
SCAN_STEPS = {"text annotator", "text scan"}


def _confidence(given: object) -> float:
    """0 to 1, as asked for. A model that answers 95 means 95%: taken as it is, it would pass every check of a
    doubtful ID. What is no confidence at all is 0, which sends the term to review."""
    try:
        value = float(given or 0.0)  # type: ignore[arg-type]
    except TypeError, ValueError, OverflowError:
        return 0.0
    if 1 < value <= 100:
        value /= 100
    return value if 0 <= value <= 1 else 0.0


def _failed(source: str, step: str, about: str, error: object = "", missing: str = "") -> FailedLookup:
    """One lookup that got no answer. `error`: the exception, or what was said of it."""
    said = type(error).__name__ if isinstance(error, BaseException) else str(error)
    return FailedLookup(
        source=source,
        step=step,
        about=about,
        error=said[:200],
        missing=missing,
        redo="analyze again" if step in AGAIN else "retry",
    )


def _key(f: FailedLookup) -> tuple:
    return (f.source, f.step, f.about, f.missing)


def _replace_failures(run: AnalysisResult, steps: set[str], new: list[FailedLookup]) -> None:
    """What failed of `steps`, asked again: `new` replaces what the run listed for them. A run from before the
    list keeps its notes, which alone say what failed then, and is told only what fails now."""
    if run.failed_lookups is None:
        run.notes += [n for n in _gap_notes([f for f in new if f.step in NOTED]) if n not in run.notes]
        run.incomplete = run.incomplete or any(f.step in MAKE_INCOMPLETE for f in new)
        return
    run.failed_lookups = [f for f in run.failed_lookups if f.step not in steps] + new
    _settle(run)


def _settle(run: AnalysisResult) -> None:
    """The notes and `incomplete` follow the run's failed lookups: one entry for each, said once."""
    if run.failed_lookups is None:  # a run from before the list: its notes are all there is
        return
    run.failed_lookups = list({(*_key(f), f.error): f for f in run.failed_lookups}.values())
    run.notes = [n for n in run.notes if not n.startswith(GAP_NOTE)]
    run.notes += _gap_notes([f for f in run.failed_lookups if f.step in NOTED])
    run.incomplete = any(f.step in MAKE_INCOMPLETE for f in run.failed_lookups)


def _id_failures(identifiers: list[dict]) -> list[FailedLookup]:
    lost = "what this ID written in the text refers to is not known"
    return [
        _failed(x["source"], "ID in text", i.get("found") or i.get("id", ""), x["error"], lost)
        for i in identifiers
        if not i.get("refers_to")
        for x in i.get("failed", [])
    ]


def _scan_failures(got: dict, step: str) -> list[FailedLookup]:
    """The text annotators that did not answer, from what `annotate` gave."""
    if step == "text annotator":
        lost = "terms it would have found are not in this answer"
    else:
        lost = "terms it finds are not in this answer yet"
    return [_failed(x["source"], step, "the text", x["error"], x.get("missing") or lost) for x in got.get("failed", [])]


def _connection_failures(res: dict) -> list[FailedLookup]:
    lost = "a connection may be missing"
    out = []
    for w in res.get("warnings", []):
        named = re.match(r"([a-z][a-z0-9_]*): ", w)
        source = "pubtator" if "PubTator" in w or not named else named.group(1)
        about = re.search(r"\b(?:for|of) ([A-Za-z][\w.]*:[\w.]+|rs\d+)", w)
        out.append(_failed(source, "literature connections", about.group(1) if about else "", w, lost))
    return out


def _drop_connections(run: AnalysisResult, had: Collection[str | None]) -> None:
    """Connections of an ID the run had and has no more, because a person took it away, go with it."""
    gone = set(had) - {a.curie for a in run.annotations}

    def stands(c: dict, end: str) -> bool:
        ids = c.get(f"{end}_ids") or [c.get(f"{end}_id")]
        return not all(i in gone for i in ids)

    if gone:
        run.literature_connections = [
            c for c in run.literature_connections if stands(c, "subject") and stands(c, "object")
        ]


def _take_connections(run: AnalysisResult, res: dict) -> None:
    """A run's literature connections, asked again, and what did not answer of them."""
    run.literature_connections = res.get("connections", [])
    run.variant_links = res.get("variant_links", [])
    run.notes = [n for n in run.notes if not n.startswith(CONNECT_NOTE)] + _connection_notes(run.run_id, res)
    _replace_failures(run, {"literature connections"}, _connection_failures(res))


_CHECKED = (
    "curie",
    "kind",
    "label",
    "ontology",
    "id_check",
    "xrefs",
    "codes",
    "related",
    "match_type",
    "confidence",
    "rationale",
)
READ_BACK = "read back from its definition"
_CHECK_SAYS = (
    "not for annotation",
    "is not under",
    "the label given",
    " could not be verified",
    "could not be looked up",
    " is obsolete",
    " has low confidence",
    "not found",
    "the text contains neither",
)


NOT_FOR_ANNOTATION = ["do_not_annotate", "do_not_manually_annotate", "not4curation", "not_recommended_for_annotation"]
GO_BRANCHES = {
    "GO:0008150": "biological_process",
    "GO:0003674": "molecular_function",
    "GO:0005575": "cellular_component",
}
GO_KINDS = ("biological_process", "molecular_function", "cellular_component")  # what a GO term can be listed as
KIND_BRANCHES = {
    "biological_process": {"GO": "GO:0008150"},
    "pathway": {"GO": "GO:0008150"},
    "molecular_function": {"GO": "GO:0003674"},
    "cellular_component": {"GO": "GO:0005575"},
    # Phenotypic abnormality, and Clinical modifier (onset, course, severity: 'congenital', 'progressive').
    "phenotype": {"HP": ["HP:0000118", "HP:0012823"]},
}


def _folded(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


def _said_kind(kind: str) -> str:
    return {
        "biological_process": "process",
        "molecular_function": "function",
        "cellular_component": "cell location",
    }.get(kind, kind.replace("_", " "))


def _check_label(ann: Annotation, names: list[str], reasons: list[str]) -> None:
    """The label a calling AI gave with its ID, against the term's names (for an obsolete ID, those of its
    replacement too): an ID mistyped into another real one keeps a label that does not fit it. A gene may be given
    by its symbol or its name ('DMD (human): dystrophin')."""
    given = ann.label_given
    if not given or not names:
        return
    forms = set()
    for n in names:
        symbol, _, name = n.partition(":")
        forms |= {normalize(f) for f in (n, symbol.split("(")[0], name) if f and f.strip()}
    if normalize(given) not in forms:
        reasons.append(
            f"'{ann.mention}': the label given with {ann.curie}, '{given}', is not its label or a synonym "
            f"('{ann.label or names[0]}'); the ID may not be the one meant"
        )


def _made_by_check(reason: str, mention: str) -> bool:
    """A review reason the check of a term's ID gave, and that checking it again replaces."""
    if READ_BACK in reason:  # what the second look said, whatever words it used
        return False
    return reason.startswith(f"'{mention}'") and any(s in reason for s in _CHECK_SAYS)


def _take_terms(run: AnalysisResult, before: AnalysisResult, asked: AnalysisResult) -> set[str]:
    """The terms asked again (`asked`, from `before`), into the run as it is now. A term a person changed
    meanwhile is left as they made it; gives the IDs of those."""
    left: set[str] = set()
    for old, new in zip(before.annotations, asked.annotations, strict=True):
        if old == new:
            continue
        mine = next((i for i, a in enumerate(run.annotations) if a == old), None)
        if mine is None:
            left.add(old.curie or "")
            continue
        run.annotations[mine] = new
    removed = set(before.review_reasons) - set(asked.review_reasons)
    run.review_reasons = [r for r in run.review_reasons if r not in removed]
    if run.status != "reviewed":
        run.review_reasons += [
            r for r in asked.review_reasons if r not in before.review_reasons and r not in run.review_reasons
        ]
    run.notes += [n for n in asked.notes if n not in before.notes and n not in run.notes]
    return left


def _retry_answer(run: AnalysisResult, todo: list[FailedLookup], gone: list[FailedLookup], note: str = "") -> dict:
    now = {_key(f) for f in run.failed_lookups or []}
    listed = run.failed_lookups or []
    return {
        "status": run.status,
        **({"awaiting_check": run.awaiting_check} if run.awaiting_check else {}),
        "incomplete": run.incomplete,
        "retried": len(todo) - len(gone),
        "answered": [f.model_dump() for f in todo if _key(f) not in now and f not in gone],
        "still_failing": [f.model_dump() for f in listed if f.redo == "retry"],
        "needs_new_analysis": [f.model_dump() for f in listed if f.redo != "retry"],
        "no_longer_in_run": [f.model_dump() for f in gone],
        "failed_sources": run.failed_sources,
        **({"note": note} if note else {}),
    }


def _pick(a: Annotation) -> dict:
    """An annotation as the choice that made it, to build it again."""
    return {
        "mention": a.mention,
        "kind": a.kind,
        "implied": a.implied,
        "evidence": a.evidence,
        "curie": a.curie,
        "match_type": a.match_type,
        # An obsolete ID's confidence was lowered for being obsolete: its replacement gets the model's own.
        "confidence": a.model_confidence
        if a.id_check == "obsolete" and a.model_confidence is not None and a.backward_check is None
        else a.confidence,
        "rationale": a.rationale,
        "label": a.label_given,
    }


def _shown(items: list[str], most: int, sep: str) -> str:
    return sep.join(items[:most]) + (f"{sep}and {len(items) - most} more" if len(items) > most else "")


def _gap_notes(gaps: list[FailedLookup]) -> list[str]:
    """One note for each source and what is missing because of it, however many terms it was asked about: a
    source that does not answer must not look like one that has nothing."""
    by_source: dict[tuple[str, str], list[FailedLookup]] = {}
    for g in gaps:
        by_source.setdefault((g.source, g.missing), []).append(g)
    notes = []
    for (source, lost), found in by_source.items():
        errors = ", ".join(dict.fromkeys(g.error for g in found if g.error))
        said = (f"'{g.about}'" if g.step in PHRASES else g.about for g in found)
        terms = _shown(list(dict.fromkeys(said)), 5, ", ")
        notes.append(f"{GAP_NOTE} {source} did not answer for {terms}{f' ({errors})' if errors else ''}; {lost}")
    return notes


def _connection_notes(run_id: str, res: dict) -> list[str]:
    """What PubTator3 did not answer, as a note: an outage must not look like 'not connected'."""
    if not (warnings := res.get("warnings")):
        return []
    return [
        f"{CONNECT_NOTE} incomplete, so a connection may be missing. {_shown(warnings, 3, '; ')}. To ask again: "
        f"find_literature_connections(run_id), or `biogrounder connect --run {run_id}`"
    ]


SCAN_MANY = 200  # texts in one scan_many call
COLLECT_SECONDS = 5.0  # the least time complete_run gives the annotators: enough to collect a finished job


def _hint_key(h: dict) -> tuple:
    return (h.get("source"), h.get("curie"), h.get("text"), h.get("start"), h.get("end"))


CHECK_NEXT = (
    "This answer is not finished. The text does not name the terms in to_check, so they rest on your judgement alone, "
    "and your confidence in them is not evidence. Read each definition there, and judge again whether the text says "
    "that: exact, broader, narrower, related or unsupported, with the words of the text that say it. Then call "
    "record_check(run_id, verdicts). Say so honestly when a term does not hold: it goes to a person for review. "
    "Until then tell the person that these terms are unchecked."
)
UNNAMED_NOTE = "chosen term(s) are not named in the text"
MISSED_NOTE = "possibly missed"  # how a review reason speaks of terms the annotators found and the run has not


def _id_key(curie: str) -> str:
    """An ID compared across the ways it is written: 'MESH:D020388', 'MeSH:D020388', 'mesh:D020388'."""
    prefix, _, local = curie.partition(":")
    return f"{''.join(c for c in prefix.lower() if c.isalnum())}:{local.strip().lower()}"


NO_IDS = "no term was given an ID"


def _kind_of_id(curie: str) -> str:
    """The kind of term an ID stands for, where its prefix tells."""
    return {
        "MONDO": "disease",
        "DOID": "disease",
        "HP": "phenotype",
        "MP": "phenotype",
        "NCBIGENE": "gene",
        "GO": "biological_process",
        "MAXO": "medical_action",
        "CHEBI": "chemical",
        "UBERON": "anatomy",
        "CL": "cell_type",
        "NCBITAXON": "organism",
        "CELLOSAURUS": "cell_line",
        "REACTOME": "pathway",
    }.get(curie.split(":")[0].upper(), "other")


def _ids(annotations: Iterable[Annotation]) -> list[str]:
    return list(dict.fromkeys(a.curie for a in annotations if a.curie))


def _unnamed_note(unnamed: list[str], held: bool) -> list[str]:
    """What a run the calling AI recorded is told of the terms it chose that the text does not name. `held`: the
    run is unfinished until they are checked."""
    if not unnamed:
        return []
    shown = ", ".join(unnamed[:8]) + (", ..." if len(unnamed) > 8 else "")
    then = (
        "The run is unfinished until each is judged again from its definition: check_support with this "
        "run_id reads them back, and record_check takes the verdicts."
        if held
        else "check_support with this run_id reads each back from its definition: judge them again."
    )
    return [f"{len(unnamed)} {UNNAMED_NOTE} ({shown}), so they rest on judgement alone. {then}"]


def _flag_no_ids(result: AnalysisResult) -> None:
    """A run in which no term has an ID is for a person to look at: a model that read nothing from a text full
    of terms gives the same answer as a text without any. The reason is worded from the run as it is now."""
    result.review_reasons = [r for r in result.review_reasons if not r.startswith(NO_IDS)]
    if any(a.curie for a in result.annotations):
        return
    n = len(result.annotations)
    reason = f"{NO_IDS}: " + (
        f"{n} phrase(s) were read from the text" if n else "nothing to look up was read from the text"
    )
    if found := list(dict.fromkeys(h.get("label") or h["curie"] for h in result.possibly_missed)):
        more = " and others" if len(found) > 5 else ""
        reason += f", but the text annotators found {', '.join(found[:5])}{more}"
    result.review_reasons.insert(0, reason)
    result.status = "needs_review"


def _take_in_scan(
    result: AnalysisResult,
    hints: list[dict],
    rejected: Collection[str] = (),
    review: bool = True,
    systems: dict | None = None,
) -> None:
    """Set what the outside text annotators found beside what the run chose: the terms it did not choose are
    possibly missed (unless a person rejected that ID for a phrase of this text, or the run has it under
    another ID: an equivalent or a code), and a chosen term an annotator found in this text has support its own
    names did not give. With `review`, a possibly missed term sends the run to review: a person should look."""
    result.outside_annotations = hints
    grounded = {a.curie for a in result.annotations if a.curie} | set(rejected)
    same = {_id_key(x) for a in result.annotations if a.curie for x in [a.curie, *a.xrefs]}
    # codes are kept by system name ('Disease Ontology'); config.yaml code_systems gives its prefixes ('DOID')
    same |= {
        _id_key(f"{name}:{v}")
        for a in result.annotations
        for system, vs in a.codes.items()
        for name in [system, *((systems or {}).get(system) or [])]
        for v in vs
    }
    same |= {_id_key(i["id"]) for i in result.identifiers_in_text if i.get("id")}  # written in the text: listed there
    missed = [
        h for h in hints if h["curie"] not in grounded and ":?" not in h["curie"] and _id_key(h["curie"]) not in same
    ]
    result.possibly_missed = list({h["curie"]: h for h in missed}.values())[:30]
    result.review_reasons = [r for r in result.review_reasons if not r.startswith(MISSED_NOTE)]
    review = review and result.status != "reviewed"  # a person's review is not reopened
    if review and result.possibly_missed and any(a.curie for a in result.annotations):  # none: NO_IDS says it
        found = list(dict.fromkeys(h.get("label") or h["curie"] for h in result.possibly_missed))
        more = f" and {len(found) - 5} more" if len(found) > 5 else ""
        result.review_reasons.append(
            f"{MISSED_NOTE}: the text annotators found {', '.join(found[:5])}{more}, which the run does not have "
            "(possibly_missed). Add one that was missed with a correction (mention and correct_curie)"
        )
    found_outside = {h["curie"] for h in hints}
    for a in result.annotations:
        if a.curie in found_outside and a.text_support in BELOW_ANNOTATOR:
            if a.text_support == "none":
                gone = unsupported_reason(a)
                result.review_reasons = [r for r in result.review_reasons if r != gone]
            a.text_support = "annotator"


def _from_line(found: SourceOrganism, line: Annotation | None) -> None:
    """A cell line's species, from its record, for a source the reading gave as that line."""
    species = next(
        (r for r in (line.related if line else []) if r.get("relation") == "species of origin" and r.get("id")), None
    )
    found.basis, found.cell_line = "cell line", line.curie if line else None
    found.curie, found.label = (species["id"], species.get("label") or species["id"]) if species else (None, None)
    found.organism = found.label or ""


def _refresh_line_sources(run: AnalysisResult) -> None:
    """After a correction: a source taken from a cell line follows what the run now says that line is."""
    if not run.source_organisms:
        return
    kept = []
    for s in run.source_organisms:
        if s.basis != "cell line":
            kept.append(s)
            continue
        line = next(
            (
                a
                for a in run.annotations
                if a.kind == "cell_line"
                and a.curie
                and any(in_text(s.quote, m) for m in (a.mention, *a.other_mentions) if m)
            ),
            None,
        )
        if line is None:
            run.notes.append(
                f"source organism: '{s.quote}' has no cell line in the run any more, so no species is taken from it"
            )
            continue
        if line.curie != s.cell_line:
            _from_line(s, line)
        kept.append(s)
    run.source_organisms = kept


def _concept(a: Annotation) -> Concept:
    origin = [str(r.get("id") or "") for r in a.related if r.get("relation") == "species of origin"]
    taxa = tuple(int(t) for i in origin if (t := i.removeprefix("NCBITaxon:")).isdigit())
    return Concept(a.kind, [a.mention, *a.other_mentions], a.curie, a.label, taxa)


def _foreign_genes(annotations: list[Annotation], about: TextSpecies) -> list[Annotation]:
    """The genes shown for a species there is no sign of in the text."""
    return [
        a
        for a in annotations
        if a.kind == "gene" and a.curie and (species := gene_species_of(a.label)) and not about.shows(species)
    ]


def _pairs(counterparts: list[Counterpart]) -> str:
    return ", ".join(f"{c.species} {c.symbol} ({c.gene})" for c in counterparts)


def _counterpart_note(a: Annotation, gene_species: str) -> str:
    others = ""
    if a.other_counterparts:
        named = "; ".join(f"{c.species} {c.symbol} ({c.gene})" for c in a.other_counterparts)
        others = f" Its counterpart in the other species searched is as good a stand-in: {named} (other_counterparts)."
    return (
        f"'{a.mention}' -> {a.curie} is the {gene_species_of(a.label)} counterpart of the text's own gene, "
        f"{_pairs(a.counterpart_of)} (NCBI ortholog data): genes are searched only in {gene_species} "
        f"(gene_species in config.yaml).{others}"
    )


def _species_notes(
    annotations: list[Annotation],
    gene_species: str,
    checked: Collection[str] = (),
    why: str = "",
    offered: dict[str, Candidate] | None = None,
    about: TextSpecies | None = None,
) -> list[str]:
    """Say so when a gene is shown for another species than the text's, because the text's species is not
    among those genes are searched in (config.yaml gene_species): 'Bsep' in rat hepatocytes comes back as the
    mouse gene. The searched species' gene is still useful; passing it off as the text's is not.

    `checked`: the genes the orthology source was asked about; `why`: the reason it was not asked about others;
    `offered`: the candidates it paired with the text's own gene."""
    about = about or species_of(map(_concept, annotations))
    missing = not_searched(about.named, gene_species)
    if not missing:
        return []
    which = ", ".join(sorted(s.label for s in missing))
    only = f"genes are searched only in {gene_species} (gene_species in config.yaml)"
    notes = []
    for a in annotations:
        if a.kind == "gene" and not a.curie and not a.implied and a.rationale != NO_DECISION:
            # Nothing was chosen, perhaps because only other species' genes were offered. Say why that is.
            theirs = [c for i in a.alternatives if (c := (offered or {}).get(i)) is not None]
            if theirs:
                notes.append(
                    f"'{a.mention}' was left without an ID, though the counterpart of the text's own gene was "
                    f"offered: {'; '.join(f'{c.curie} {c.label}, counterpart of {_pairs(c.counterpart_of)}' for c in theirs)}. "
                    f"The text's species is not searched: {only}."
                )
            else:
                notes.append(
                    f"'{a.mention}' was left without an ID. The text names {which}, and {only}: only those "
                    "species' genes were offered for it."
                )
    for a in _foreign_genes(annotations, about):
        shown = gene_species_of(a.label)
        if a.counterpart_of:
            a.rationale = f"[the {shown} counterpart of {_pairs(a.counterpart_of)}] {a.rationale}"
            notes.append(_counterpart_note(a, gene_species))
        else:
            said = ""
            if a.curie in checked:
                said = f" NCBI's ortholog data does not list it as the counterpart of a gene of {which}."
            elif why:
                said = f" Whether it is the counterpart of the text's own gene could not be checked ({why})."
            a.rationale = f"[the {shown} gene: genes are not searched in {which}] {a.rationale}"
            notes.append(f"'{a.mention}' -> {a.curie} is the {shown} gene. The text names {which}, and {only}.{said}")
    return notes


def _dedupe_mentions(mentions: list[Mention]) -> list[Mention]:
    seen: set[tuple[str, str]] = set()
    out = []
    for m in mentions:
        key = (m.query.lower().strip(), m.kind)
        if key in seen:
            continue
        seen.add(key)
        out.append(m)
    return out
