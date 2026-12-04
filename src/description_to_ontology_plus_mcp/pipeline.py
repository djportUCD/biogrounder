"""Orchestration: read -> retrieve -> choose -> validate -> crosswalk -> save. Plus the refine loop."""

from __future__ import annotations

import asyncio

from .brain import AnthropicBrain, BrainError
from .config import Settings
from .genes import GeneClient
from .grounding import Grounder
from .knowledge import KnowledgeStore, now
from .models import (
    AnalysisResult,
    Annotation,
    Correction,
    Example,
    ExpectedAnnotation,
    Grounding,
    Mention,
    Relation,
)
from .ols import OLSClient, ontology_for_curie
from .identifiers import IdentifierFinder, codes_from_xrefs
from .sources import SourceRegistry, key_help
from .textsim import normalize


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
        self.brain: AnthropicBrain | None = None
        if self.settings.brain == "anthropic":
            self.brain = AnthropicBrain(self.settings.model, self.settings.effort, self.settings.fallbacks)

    async def aclose(self) -> None:
        await asyncio.gather(self.ols.aclose(), self.genes.aclose(), self.sources.aclose())

    # ================================================================ analyze route
    def status(self) -> dict:
        return {
            "brain": self.settings.brain,
            "model": self.settings.model if self.brain else None,
            "knowledge_dir": str(self.store.root),
            "examples": len(self.store.list_examples()),
            "guidelines": len(self.store.list_guidelines()),
            "dictionary": {s: len(self.store.list_dictionary(s)) for s in ("confirmed", "learned", "rejected")},
            "auto_learn": bool(self.store.config.get("learning", {}).get("auto_learn", True)),
            "routes": list(self.settings.routes),
            "ontology_service": self.settings.ols_base,
            "sources": {s.id: ("active" if (st := self.sources.state(s))["active"] else st["reason"]) for s in self.sources.specs()},
        }

    def learning_context(self, text: str, exclude_examples: set[str] | None = None) -> dict:
        """Everything the reasoning step should see: similar examples, rules, dictionary entries."""
        examples = self.store.similar_examples(text, exclude=exclude_examples)
        return {
            "examples": [e.model_dump() for e in examples],
            "guidelines": [g.model_dump() for g in self.store.list_guidelines()],
            "dictionary": [e.model_dump() for e in self.store.entries_in_text(text)],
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
        if not self.sources.annotators_active():
            return await self.sources.annotate(text)  # explains which annotator needs a key
        if wait_seconds is None:
            wait_seconds = float((self.store.config.get("literature") or {}).get("scan_wait_seconds", 120))
        scan_id = self.sources.start_scan(text)
        return await self.sources.scan_result(scan_id, wait_seconds)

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
    ) -> AnalysisResult:
        if self.brain is None:
            raise BrainUnavailable(
                "No server-side brain is configured (set ANTHROPIC_API_KEY). In 'client' mode, the calling AI "
                "does the reading: call get_learning_context, then ground_terms, then record_analysis."
            )
        text = text.strip()
        if not text:
            raise ValueError("text is empty")
        examples = self.store.similar_examples(text, exclude=exclude_examples)
        guidelines = self.store.list_guidelines()
        dictionary = self.store.entries_in_text(text)

        # Fast annotators (e.g. BioPortal) inform the reading; slow ones (PubTator) run alongside it.
        fast = await self.sources.annotate(text, fast_only=True)
        slow = asyncio.create_task(self.sources.annotate(text, slow_only=True))
        reading = await self.brain.read(text, examples, guidelines, dictionary, focus, hints=fast.get("hints", []))
        mentions = _dedupe_mentions(reading.mentions)
        groundings = await self.grounder.ground_many(mentions)
        ontologies = [self.store.ontologies_for(m.kind) for m in mentions]
        adjudication = await self.brain.choose(text, reading, groundings, ontologies, examples, guidelines)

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
                    "rationale": d.rationale if d else "no decision returned",
                }
            )
        result = await self._finalize(
            text=text,
            summary=reading.summary,
            function=reading.function,
            mechanism=reading.mechanism,
            why=reading.why,
            relations=reading.relations,
            picks=picks,
            groundings=groundings,
            brain=self.brain.name,
            examples_used=[e.id for e in examples],
        )
        for g in groundings:
            for w in g.warnings:
                result.review_reasons.append(f"'{g.mention.text}': {w}")
        try:
            late = await asyncio.wait_for(slow, timeout=float((self.store.config.get("literature") or {}).get("scan_wait_seconds", 120)))
        except (asyncio.TimeoutError, Exception):
            late = {"hints": [], "warnings": ["slow text annotator did not finish"]}
        result.outside_annotations = fast.get("hints", []) + late.get("hints", [])
        grounded = {a.curie for a in result.annotations if a.curie}
        missed = [h for h in result.outside_annotations if h["curie"] not in grounded and ":?" not in h["curie"]]
        if missed:
            result.possibly_missed = list({h["curie"]: h for h in missed}.values())[:30]
        if (self.store.config.get("literature") or {}).get("connections_in_analysis", True):
            try:
                result.literature_connections = (await self.literature_connections(
                    [a.model_dump() for a in result.annotations if a.curie]))["connections"]
            except Exception:
                pass
        if result.review_reasons:
            result.status = "needs_review"
        if save:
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
    ) -> AnalysisResult:
        """Validate and save an analysis whose reasoning was done by the calling AI."""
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
        )
        result.learned = self.learn_from(result, source="ai")
        self.store.save_run(result)
        return result

    async def connect_run(self, run_id: str) -> dict:
        """Literature connections for a saved run's grounded terms; stored on the run."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"run {run_id} not found")
        terms = [a.model_dump() for a in run.annotations if a.curie]
        res = await self.literature_connections(terms)
        run.literature_connections = res["connections"]
        self.store.save_run(run)
        return {"run_id": run_id, **res}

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
    ) -> AnalysisResult:
        cfg = self.store.config
        threshold = float(cfg.get("review_threshold", 0.6))
        crosswalk_targets: dict = cfg.get("crosswalk", {})
        systems: dict = cfg.get("code_systems") or {}
        reasons: list[str] = []

        async def build(i: int, p: dict) -> Annotation:
            ann = Annotation(
                mention=p.get("mention", ""),
                kind=p.get("kind") or "other",
                implied=bool(p.get("implied", False)),
                evidence=p.get("evidence", "") or "",
                curie=(p.get("curie") or None),
                match_type=p.get("match_type") or ("none" if not p.get("curie") else "exact"),
                confidence=float(p.get("confidence") or 0.0),
                rationale=p.get("rationale", "") or "",
            )
            cands = groundings[i].candidates if groundings else []
            ann.alternatives = [c.curie for c in cands if c.curie != ann.curie][:4]
            if not ann.curie:
                ann.match_type, ann.confidence = "none", 0.0
                return ann
            chosen = next((c for c in cands if c.curie == ann.curie), None)
            if groundings is not None and chosen is None:
                reasons.append(f"'{ann.mention}': model chose {ann.curie}, which was not a candidate; dropped")
                ann.rationale = f"[dropped {ann.curie}: not among retrieved candidates] {ann.rationale}"
                ann.curie, ann.match_type, ann.confidence = None, "none", 0.0
                return ann
            if ann.curie.startswith("NCBIGene:"):  # genes come from MyGene.info, not OLS
                gene = (chosen if chosen is not None and chosen.ontology == "ncbigene" and "(" in chosen.label else None) \
                    or await self.genes.get(ann.curie)
                if gene is None:
                    reasons.append(f"'{ann.mention}': {ann.curie} not found in MyGene.info; dropped")
                    ann.rationale = f"[dropped {ann.curie}: not found] {ann.rationale}"
                    ann.curie, ann.match_type, ann.confidence = None, "none", 0.0
                    return ann
                ann.ontology, ann.label, ann.xrefs = "ncbigene", gene.label, list(gene.xrefs)
                ann.codes = codes_from_xrefs([ann.curie, *gene.xrefs], systems)
                ann.sources = chosen.source.split(",") if chosen is not None else []
                await self.add_monarch(ann, systems)
                return ann
            # Verify the ID really exists and is current, with whichever service is its authority.
            try:
                term = await self.sources.resolve(ann.curie)
            except Exception:
                term = None
            if term is None:
                if chosen is not None:  # service hiccup; trust the search hit
                    ann.label, ann.ontology = chosen.label, chosen.ontology
                    return ann
                reasons.append(f"'{ann.mention}': {ann.curie} not found in the ontology service; dropped")
                ann.rationale = f"[dropped {ann.curie}: not found] {ann.rationale}"
                ann.curie, ann.match_type, ann.confidence = None, "none", 0.0
                return ann
            if term.obsolete:
                reasons.append(f"'{ann.mention}': {ann.curie} is obsolete" + (f" (replaced by {term.replaced_by})" if term.replaced_by else ""))
                ann.confidence = min(ann.confidence, 0.3)
            ann.label, ann.ontology = term.label, term.ontology
            ann.sources = chosen.source.split(",") if chosen is not None else []
            targets = crosswalk_targets.get(ontology_for_curie(ann.curie), [])
            xrefs: list[str] = []
            for t in targets:
                try:
                    xrefs += await self.ols.crosswalk(ann.curie, t)
                except Exception:
                    pass
            ann.xrefs = list(dict.fromkeys(xrefs))
            all_xrefs = [ann.curie, *term.xrefs, *ann.xrefs, *(chosen.xrefs if chosen is not None else [])]
            ann.codes = codes_from_xrefs(all_xrefs, systems)
            await self.add_monarch(ann, systems)
            return ann

        annotations, identifiers = await asyncio.gather(
            asyncio.gather(*(build(i, p) for i, p in enumerate(picks))), self.identifiers.resolve(text)
        )
        annotations = list(annotations)
        for a in annotations:
            if a.curie and a.confidence < threshold:
                reasons.append(f"'{a.mention}' -> {a.curie} has low confidence ({a.confidence:.2f})")
            if not a.curie and not a.implied:
                reasons.append(f"'{a.mention}' could not be grounded")
        return AnalysisResult(
            run_id=self.store.new_run_id(),
            created=now(),
            text=text,
            summary=summary,
            function=function,
            mechanism=mechanism,
            why=why,
            relations=relations,
            annotations=annotations,
            status="needs_review" if reasons else "auto",
            review_reasons=list(dict.fromkeys(reasons)),
            brain=brain,
            examples_used=examples_used,
            identifiers_in_text=identifiers,
        )

    # ================================================================ connections in the literature
    async def literature_connections(self, terms: list[dict], with_papers: bool = True) -> dict:
        """How grounded genes, diseases and chemicals are connected in PubMed, from PubTator3's mined
        relations (treat, cause, associate, inhibit, ...), with paper counts and example papers."""
        lit = self.sources.literature()
        if lit is None:
            return {"connections": [], "note": "the pubtator source is not active"}
        cfg = self.store.config.get("literature") or {}
        max_entities = int(cfg.get("max_entities", 8))
        uniq = list({t["curie"]: t for t in terms if t.get("curie")}.values())
        mapped = []
        for t in uniq:
            if len(mapped) >= max_entities:
                break
            try:
                e = await lit.entity_id(t)
            except Exception:
                e = None
            if e:
                mapped.append({**e, "curie": t["curie"], "label": t.get("label", "")})
        connections = []
        for i in range(len(mapped)):
            for j in range(i + 1, len(mapped)):
                a, b = mapped[i], mapped[j]
                try:
                    rels = await lit.relations(a["pubtator_id"], b["pubtator_id"])
                except Exception:
                    continue
                for r in rels:
                    src = a if r.get("source") == a["pubtator_id"] else b
                    dst = b if src is a else a
                    connections.append({"subject": src["label"] or src["name"], "subject_id": src["curie"],
                                        "relation": r.get("type"), "object": dst["label"] or dst["name"], "object_id": dst["curie"],
                                        "publications": r.get("publications", 0),
                                        "_pair": (a["pubtator_id"], b["pubtator_id"])})
        connections.sort(key=lambda c: -(c["publications"] or 0))
        if with_papers:
            done: dict = {}
            for c in connections[: int(cfg.get("papers_for_top", 5))]:
                if c["_pair"] not in done:
                    try:
                        done[c["_pair"]] = await lit.papers(*c["_pair"], n=int(cfg.get("papers_per_connection", 3)))
                    except Exception:
                        done[c["_pair"]] = None
                if done[c["_pair"]]:
                    c["example_papers"] = done[c["_pair"]]["top"]
        for c in connections:
            c.pop("_pair", None)
        return {
            "entities": mapped,
            "connections": connections,
            "not_mapped": [t["curie"] for t in uniq if t["curie"] not in {m["curie"] for m in mapped}],
            "note": "Mined automatically from PubMed by PubTator3: evidence that papers discuss these together, "
                    "not curated facts. Read the example papers before relying on one.",
        }

    # Prefixes Monarch keys its records by. Genes are found through their HGNC (human) or MGI (mouse) code.
    MONARCH_PREFIXES = {"MONDO", "HP", "MP", "ZP"}

    async def add_monarch(self, ann, systems: dict) -> None:
        """Add codes and linked terms from the Monarch Initiative knowledge graph to one annotation.

        A disease is looked up by its MONDO ID (its own, or the one it maps to); a gene by its HGNC or MGI
        code, which gives the MONDO diseases it causes. Monarch being down never breaks an analysis."""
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
        except Exception:
            return
        if not rec:
            return
        added = False
        for system, values in codes_from_xrefs([key, *rec["xrefs"]], systems).items():
            have = ann.codes.setdefault(system, [])
            new = [v for v in values if v not in have]
            have.extend(new)
            added = added or bool(new)
        ann.related = rec["related"][:25]
        if (added or ann.related) and "monarch" not in ann.sources:
            ann.sources.append("monarch")

    async def literature_for_ids(self, curies: list[str]) -> dict:
        """literature_connections for bare IDs: look each up, work out its kind and codes, then connect."""
        kinds = {"ncbigene": "gene", "mondo": "disease", "doid": "disease", "hp": "phenotype", "mp": "phenotype",
                 "chebi": "chemical"}
        systems = self.store.config.get("code_systems") or {}
        terms = []
        for c in curies:
            t = await self.sources.resolve(c)
            if t is None:
                terms.append({"curie": c})
                continue
            onto = (t.ontology or c.split(":")[0]).lower()
            terms.append({"curie": c, "label": t.label, "ontology": onto, "kind": kinds.get(onto, ""),
                          "synonyms": list(getattr(t, "synonyms", None) or [])[:3],
                          "codes": codes_from_xrefs([c, *(t.xrefs or [])], systems)})
        return await self.literature_connections(terms)

    async def what_does_this_refer_to(self, text: str, focus: str | None = None) -> dict:
        """The front door: what disease / function / gene / tissue / chemical / code does this text refer to?

        With a server-side brain, the whole pipeline runs and the answer comes back grouped by category,
        with medical codes, identifiers found in the text and connections in the literature. Without one,
        it returns everything the calling AI needs to answer it itself."""
        if self.brain is not None:
            res = await self.analyze(text, focus=focus)
            out = {"answer": res.references(), "summary": res.summary, "function": res.function,
                   "mechanism": res.mechanism, "why": res.why, "connections": [r.model_dump() for r in res.relations],
                   "literature_connections": res.literature_connections, "run_id": res.run_id, "status": res.status,
                   "review_reasons": res.review_reasons}
            return out
        scan_id = self.sources.start_scan(text) if self.sources.annotators_active() else None
        return {
            "mode": "client: you (the calling AI) do the reading; this server finds, checks and records",
            "identifiers_in_text": await self.identifiers.resolve(text),
            "context": self.learning_context(text),
            "outside_scan": ({"scan_id": scan_id, "how": "call get_scan_result(scan_id) for terms outside annotators found"}
                             if scan_id else "no text annotator active"),
            "steps": [
                "1. Read the text: what it is, what it does (function), how (mechanism), why, and the connection points.",
                "2. List every concept worth an ID - diseases, phenotypes, genes, functions/processes, pathways, "
                "tissues/anatomy, cell types, chemicals, organisms, assays - named or clearly implied.",
                "3. ground_terms with them; choose IDs only from the candidates. Use ask_source for hard ones.",
                "4. record_analysis: IDs are verified, medical codes (OMIM, ICD, MeSH, UMLS, SNOMED CT, ...) are added, "
                "and the answer comes back grouped by category under 'references'.",
                "5. Optionally find_literature_connections(run_id) for how the findings connect in PubMed.",
            ],
        }

    # ================================================================ the "plus": learning from use
    def learn_from(self, result: AnalysisResult, source: str) -> list[str]:
        """Add confident mappings from an analysis to the learning dictionary.

        Only exact, high-confidence, verified mappings of phrases actually in the text are learned,
        and only when the phrase is a new way of saying the term (not just its label, which search
        already finds). Learned entries are weak priors until a person confirms or rejects them.
        """
        learning = self.store.config.get("learning", {}) or {}
        if not learning.get("auto_learn", True):
            return []
        min_conf = float(learning.get("min_confidence", 0.85))
        flagged = " ".join(result.review_reasons)
        out = []
        for a in result.annotations:
            if not a.curie or a.implied or a.match_type != "exact" or a.confidence < min_conf:
                continue
            if f"'{a.mention}'" in flagged:  # anything flagged for review is not learned
                continue
            if a.label and normalize(a.label.split(":")[0] if a.ontology == "ncbigene" else a.label) == normalize(a.mention):
                continue
            entry, changed = self.store.upsert_entry(
                a.mention, a.curie, "learned", source=source, kind=a.kind, label=a.label or "",
                note=f"from run {result.run_id}",
            )
            if changed:
                out.append(f"{entry.phrase} -> {entry.curie} ({entry.status}, x{entry.count})")
        return out

    async def learn_term(
        self, phrase: str, curie: str, kind: str | None = None, note: str = "", status: str = "learned",
        source: str = "ai",
    ) -> dict:
        """Add one phrase -> ID entry to the dictionary after checking the ID exists."""
        term = await self.sources.resolve(curie)
        if term is None:
            return {"error": f"{curie} was not found in its source (OLS, MyGene or the source that owns the prefix); nothing learned"}
        if term.obsolete:
            return {"error": f"{curie} is obsolete" + (f"; use {term.replaced_by}" if term.replaced_by else "")}
        label = term.label
        entry, changed = self.store.upsert_entry(phrase, curie, status, source=source, kind=kind, label=label, note=note)
        return {"entry": entry.model_dump(), "changed": changed}

    # ================================================================ refine route
    async def feedback(self, run_id: str | None, corrections: list[Correction]) -> dict:
        """A person's corrections. Each becomes a confirmed or rejected dictionary entry."""
        run = self.store.get_run(run_id) if run_id else None
        if run_id and run is None:
            raise KeyError(f"run {run_id} not found")
        recorded, problems = [], []
        for c in corrections:
            kind = c.kind
            ann = None
            if run:
                ann = next((a for a in run.annotations if a.mention.lower() == c.mention.lower()), None)
                kind = kind or (ann.kind if ann else None)
            if c.wrong_curie:
                e, _ = self.store.upsert_entry(c.mention, c.wrong_curie, "rejected", "curator", kind, note=c.note)
                recorded.append(e.model_dump())
            if c.correct_curie:
                res = await self.learn_term(c.mention, c.correct_curie, kind, c.note, status="confirmed", source="curator")
                if "error" in res:
                    problems.append(res["error"])
                    continue
                recorded.append(res["entry"])
                label = res["entry"]["label"]
                if ann is not None:
                    if ann.curie and ann.curie != c.correct_curie and not c.wrong_curie:
                        self.store.upsert_entry(c.mention, ann.curie, "rejected", "curator", kind, note=c.note)
                    ann.curie, ann.label, ann.match_type, ann.confidence = c.correct_curie, label, "exact", 1.0
                    ann.rationale = f"[curator] {c.note}".strip()
            elif c.wrong_curie and ann is not None and ann.curie == c.wrong_curie:
                ann.curie, ann.label, ann.match_type, ann.confidence = None, None, "none", 0.0
                ann.rationale = f"[curator rejected {c.wrong_curie}] {c.note}".strip()
        if run:
            run.status = "reviewed"
            run.review_reasons = []
            self.store.save_run(run)
        return {"recorded": recorded, "problems": problems, "run_status": run.status if run else None}

    def confirm_run(self, run_id: str, note: str = "") -> dict:
        """A person says the whole run is right: every grounded annotation becomes a confirmed entry."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"run {run_id} not found")
        n = 0
        for a in run.annotations:
            if a.curie:
                self.store.upsert_entry(a.mention, a.curie, "confirmed", "curator", a.kind, a.label or "", note)
                n += 1
        run.status, run.review_reasons = "reviewed", []
        self.store.save_run(run)
        return {"run_id": run_id, "confirmed": n}

    def review_entry(self, phrase: str, curie: str, verdict: str, note: str = "") -> dict:
        """Confirm or reject one dictionary entry (typically a 'learned' one)."""
        if verdict not in ("confirmed", "rejected"):
            return {"error": "verdict must be 'confirmed' or 'rejected'"}
        match = next(
            (e for e in self.store.entries_for_phrase(phrase) if e.curie == curie and normalize(e.phrase) == normalize(phrase)),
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

    async def evaluate(self, example_ids: list[str] | None = None) -> dict:
        """Re-analyze each example (hiding it from itself) and score the IDs against the expected ones."""
        if self.brain is None:
            raise BrainUnavailable("evaluate needs a server-side brain (set ANTHROPIC_API_KEY)")
        examples = [e for e in self.store.list_examples() if not example_ids or e.id in example_ids]
        rows = []
        tp_all = fp_all = fn_all = 0
        for ex in examples:
            expected = {a.curie for a in ex.annotations}
            try:
                res = await self.analyze(ex.text, exclude_examples={ex.id}, save=False)
            except BrainError as exc:
                rows.append({"example": ex.id, "error": str(exc)})
                continue
            predicted: set[str] = set()
            equivalents: dict[str, str] = {}
            for a in res.annotations:
                if a.curie:
                    predicted.add(a.curie)
                    for x in a.xrefs:
                        equivalents[x] = a.curie
            hit = {c for c in expected if c in predicted or c in equivalents}
            used = {c if c in predicted else equivalents[c] for c in hit}
            missed = sorted(expected - hit)
            extra = sorted(predicted - used)
            tp, fp, fn = len(hit), len(extra), len(missed)
            tp_all, fp_all, fn_all = tp_all + tp, fp_all + fp, fn_all + fn
            rows.append(
                {
                    "example": ex.id,
                    "recall": round(tp / (tp + fn), 3) if tp + fn else None,
                    "precision": round(tp / (tp + fp), 3) if tp + fp else None,
                    "missed": missed,
                    "extra": extra,
                }
            )
        p = tp_all / (tp_all + fp_all) if tp_all + fp_all else 0.0
        r = tp_all / (tp_all + fn_all) if tp_all + fn_all else 0.0
        return {
            "examples": len(examples),
            "precision": round(p, 3),
            "recall": round(r, 3),
            "f1": round(2 * p * r / (p + r), 3) if p + r else 0.0,
            "note": "'extra' terms are not necessarily wrong: examples list the key terms, not every possible one.",
            "per_example": rows,
        }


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
