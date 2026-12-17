"""REST API (FastAPI). Same two routes as the MCP server: /analyze... and /refine/...

Interactive docs at /docs once running.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field, StringConstraints

from . import __version__
from .brain import BrainError
from .config import Settings
from .mcp_server import ChosenAnnotation, TermQuery, build_server, transport_security
from .models import (
    AnalysisResult,
    Correction,
    EntityKind,
    Example,
    ExpectedAnnotation,
    ForbiddenAnnotation,
    Mention,
    Relation,
    SaidSource,
    SupportVerdict,
)
from .pipeline import BrainUnavailable, Engine
from .security import HostGuard, TokenGuard, bearer_ok, quiet_http_logs
from .sources import SourceError

# Text to read: surrounding whitespace removed, then at least one character.
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60_000)]


class AnalyzeIn(BaseModel):
    text: Text
    focus: str | None = None


class GroundIn(BaseModel):
    terms: list[TermQuery]
    ontologies: list[str] | None = None


class RecordIn(BaseModel):
    text: str
    summary: str
    function: str
    mechanism: str
    why: str
    annotations: list[ChosenAnnotation]
    relations: list[Relation] = Field(default_factory=list)
    source_organisms: list[SaidSource] | None = Field(
        default=None,
        description="Where the method's own material comes from, with the words that say so; [] if not said.",
    )


class FeedbackIn(BaseModel):
    run_id: str | None = None
    corrections: list[Correction]


class PromoteIn(BaseModel):
    title: str
    notes: str = ""
    tags: list[str] = Field(default_factory=list)


class ExampleIn(BaseModel):
    title: str
    text: str
    annotations: list[ExpectedAnnotation]
    forbidden: list[ForbiddenAnnotation] | None = Field(
        default=None, description="What must not be in the answer. Left out when editing: what is there stays."
    )
    summary: str = ""
    function: str = ""
    mechanism: str = ""
    why: str = ""
    notes: str = ""
    tags: list[str] = Field(default_factory=list)


class GuidelineIn(BaseModel):
    text: str
    kinds: list[EntityKind] = Field(default_factory=list)


class CheckIn(BaseModel):
    run_id: str | None = None
    text: str | None = None
    curies: list[str] | None = None


class VerdictsIn(BaseModel):
    verdicts: list[SupportVerdict]


class ScoreIn(BaseModel):
    example_id: str
    run_id: str | None = None
    curies: list[str] | None = None


class EvaluateIn(BaseModel):
    example_ids: list[str] | None = None


class LearnIn(BaseModel):
    phrase: str
    curie: str
    kind: EntityKind | None = None
    note: str = ""


class AskIn(BaseModel):
    query: str
    kind: EntityKind = "other"
    limit: int = 5


class ScanIn(BaseModel):
    text: Text
    wait_seconds: float = Field(default=45, ge=0, le=120)


class ScanManyIn(BaseModel):
    texts: list[Text] = Field(min_length=1, max_length=200)
    wait_seconds: float = Field(default=30, ge=0, le=120)


class TextIn(BaseModel):
    text: Text


class ConnectionsIn(BaseModel):
    run_id: str | None = None
    curies: list[str] = Field(default_factory=list)


class NeighboursIn(BaseModel):
    curie: str
    target_kind: str = "gene"
    relation: str | None = None
    limit: int = Field(10, ge=1, le=50)


class SourceUpdateIn(BaseModel):
    enabled: bool | None = None
    kinds: list[str] | None = None
    notes: str | None = None
    helps_with: str | None = None


class ReviewIn(BaseModel):
    phrase: str
    curie: str
    verdict: str = Field(description="'confirmed' or 'rejected'")
    note: str = ""


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    quiet_http_logs()
    state: dict[str, Engine] = {}

    # The MCP server rides along at /mcp (streamable HTTP), sharing this app's Engine.
    mcp = build_server(settings, engine=lambda: state["engine"])
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, transport_security=transport_security(settings)
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state["engine"] = Engine(settings)
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            await state["engine"].aclose()

    app = FastAPI(
        title="BioGrounder",
        version=__version__,
        description="Describe biology in; function, mechanism, connection points and ontology IDs "
        "(MONDO, DO, GO, HPO, MP, ...) out. Learns from editable examples and curator feedback.",
        lifespan=lifespan,
    )

    def engine() -> Engine:
        return state["engine"]

    def require_admin(authorization: str | None = Header(default=None)) -> None:
        if settings.admin_token is None:
            return
        if not bearer_ok(authorization, settings.admin_token):
            raise HTTPException(401, "refine endpoints need 'Authorization: Bearer <BIOGROUNDER_ADMIN_TOKEN>'")

    @app.get("/status", tags=["shared"])
    def status() -> dict:
        return engine().status()

    # ================================================================ analyze route
    if "analyze" in settings.routes:
        r = APIRouter(tags=["analyze"])

        @r.post("/analyze", response_model=AnalysisResult)
        async def analyze(body: AnalyzeIn):
            try:
                return await engine().analyze(body.text, focus=body.focus)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except BrainUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc
            except BrainError as exc:
                raise HTTPException(502, str(exc)) from exc

        @r.post("/refer")
        async def refer(body: AnalyzeIn) -> dict:
            """What disease / function / gene / tissue / chemical / code / ID does this description refer to?"""
            try:
                return await engine().what_does_this_refer_to(body.text, body.focus)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except BrainError as exc:
                raise HTTPException(502, str(exc)) from exc

        @r.post("/identify")
        async def identify(body: TextIn) -> dict:
            return await engine().identify(body.text)

        @r.post("/connections")
        async def connections(body: ConnectionsIn) -> dict:
            if body.run_id:
                try:
                    return await engine().connect_run(body.run_id)
                except KeyError:
                    raise HTTPException(404, "run not found") from None
            if not body.curies:
                raise HTTPException(422, "give run_id or curies") from None
            return await engine().literature_for_ids(body.curies)

        @r.post("/connections/neighbours")
        async def neighbours(body: NeighboursIn) -> dict:
            return await engine().literature_neighbours(body.curie, body.target_kind, body.relation, body.limit)

        @r.post("/context")
        def context(body: AnalyzeIn) -> dict:
            return engine().learning_context(body.text)

        @r.post("/ground")
        async def ground(body: GroundIn) -> dict:
            mentions = [
                Mention(text=t.text, kind=t.kind, query=t.query or t.text, alt_queries=t.alt_queries)
                for t in body.terms
            ]
            return {"results": [g.model_dump() for g in await engine().ground(mentions, body.ontologies)]}

        @r.get("/terms/{curie}")
        async def term(curie: str) -> dict:
            try:
                t = await engine().resolve(curie)
            except (httpx.HTTPError, SourceError) as exc:
                raise HTTPException(503, f"could not look up {curie} ({type(exc).__name__}); try again later") from exc
            if t is None:
                raise HTTPException(404, f"{curie} not found")
            return t.model_dump()

        @r.get("/crosswalk/{curie}")
        async def crosswalk(curie: str, target: str = "DOID") -> dict:
            try:
                equivalents = await engine().ols.crosswalk(curie, target)
            except httpx.HTTPError as exc:
                raise HTTPException(503, f"could not look up {curie} ({type(exc).__name__}); try again later") from exc
            return {"curie": curie, "target": target, "equivalents": equivalents}

        @r.post("/runs", response_model=AnalysisResult)
        async def record(body: RecordIn):
            return await engine().record_client_analysis(
                body.text,
                body.summary,
                body.function,
                body.mechanism,
                body.why,
                body.relations,
                [a.model_dump() for a in body.annotations],
                brain="api-client",
                source_organisms=None
                if body.source_organisms is None
                else [s.model_dump() for s in body.source_organisms],
            )

        @r.get("/runs")
        def runs(status: str | None = None, limit: int = 20) -> dict:
            return {"runs": engine().store.list_runs(status, limit)}

        @r.get("/runs/{run_id}", response_model=AnalysisResult)
        def run(run_id: str):
            res = engine().store.get_run(run_id)
            if res is None:
                raise HTTPException(404, "run not found")
            return res

        @r.post("/runs/{run_id}/check")
        def record_check(run_id: str, body: VerdictsIn) -> dict:
            """Finish a run the caller recorded: its second look at the terms the text does not name
            (awaiting_check). POST /check/support gives their definitions."""
            try:
                return engine().record_check(run_id, body.verdicts)
            except KeyError as exc:
                raise HTTPException(404, "run not found") from exc

        @r.post("/runs/{run_id}/scan")
        async def complete_run(run_id: str, wait_seconds: float = 30) -> dict:
            """Take the finished outside text scan into a saved run: support, possibly missed terms and
            status are updated. No model is asked. scan 'running' means the run is unchanged: ask again."""
            try:
                return await engine().complete_run(run_id, min(max(wait_seconds, 0), 120))
            except KeyError as exc:
                raise HTTPException(404, "run not found") from exc

        @r.post("/runs/{run_id}/retry")
        async def retry_run(run_id: str, wait_seconds: float = 30) -> dict:
            """Ask again the outside lookups of a saved run that got no answer (failed_lookups with redo 'retry').
            No model is asked; what it chose is kept."""
            try:
                return await engine().retry_run(run_id, min(max(wait_seconds, 0), 120))
            except KeyError as exc:
                raise HTTPException(404, "run not found") from exc

        @r.get("/runs/{run_id}/kgx")
        def run_kgx(run_id: str) -> dict:
            """The run as a KGX knowledge graph (Biolink nodes and edges, with provenance)."""
            from .export import run_to_kgx

            res = engine().store.get_run(run_id)
            if res is None:
                raise HTTPException(404, "run not found")
            return run_to_kgx(res)

        @r.get("/runs/{run_id}/phenopacket")
        def run_phenopacket(run_id: str) -> dict:
            """The run as a GA4GH Phenopacket v2 (`phenopacket`), and the terms that could not go in (`left_out`)."""
            from .phenopacket import run_to_phenopacket

            res = engine().store.get_run(run_id)
            if res is None:
                raise HTTPException(404, "run not found")
            return run_to_phenopacket(res)

        @r.get("/runs/{run_id}/omop")
        def run_omop(run_id: str) -> dict:
            """The run's codes as OMOP SOURCE_TO_CONCEPT_MAP rows (concept IDs 0 until mapped with Athena)."""
            from .omop import run_to_omop

            res = engine().store.get_run(run_id)
            if res is None:
                raise HTTPException(404, "run not found")
            return run_to_omop(res)

        @r.post("/learn")
        async def learn(body: LearnIn) -> dict:
            if not engine().store.config.get("learning", {}).get("auto_learn", True):
                raise HTTPException(403, "learning is switched off in knowledge/config.yaml")
            res = await engine().learn_term(body.phrase, body.curie, body.kind, body.note, "learned", "ai")
            if "error" in res:
                raise HTTPException(422, res["error"])
            return res

        @r.get("/dictionary/lookup")
        def dictionary_lookup(phrase: str) -> dict:
            return {"entries": engine().lookup_phrase(phrase)}

        @r.get("/sources")
        def sources() -> dict:
            return {"sources": engine().list_sources()}

        @r.post("/sources/scan")
        async def scan(body: ScanIn) -> dict:
            return await engine().scan_text(body.text, body.wait_seconds)

        @r.post("/sources/scan-many")
        async def scan_many(body: ScanManyIn) -> dict:
            """Queue many texts for the slow text scan in one job; each text's result is filed on its own."""
            return await engine().scan_many(body.texts, body.wait_seconds)

        @r.get("/sources/scan/{scan_id}")
        async def scan_result(scan_id: str, wait_seconds: float = 0) -> dict:
            res = await engine().scan_result(scan_id, min(max(wait_seconds, 0), 120))
            if "error" in res and "status" not in res:
                raise HTTPException(404, res["error"])
            return res

        @r.post("/sources/{source_id}/ask")
        async def ask(source_id: str, body: AskIn) -> dict:
            res = await engine().ask_source(source_id, body.query, body.kind, body.limit)
            if "error" in res and "how_to_enable" not in res:
                raise HTTPException(404 if "no source" in res["error"] else 502, res["error"])
            return res

        @r.get("/sources/{source_id}/key-help")
        def key_help(source_id: str) -> dict:
            return engine().key_help(source_id)

        # ------------------------------------------------------------ checking answers
        @r.post("/check/support", tags=["check"])
        async def check_support(body: CheckIn) -> dict:
            """The backward check: does the text support each chosen ID, read back from its ontology?"""
            try:
                return await engine().check_support(body.run_id, body.text, body.curies)
            except KeyError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except BrainError as exc:
                raise HTTPException(502, str(exc)) from exc

        @r.post("/check/consistency", tags=["check"])
        async def check_consistency(body: CheckIn) -> dict:
            """Do the grounded terms agree with curated knowledge (phenotype fit, GO annotations, MAxO)?"""
            try:
                return await engine().check_consistency(body.run_id, body.curies)
            except KeyError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

        @r.get("/check/cases", tags=["check"])
        def test_cases() -> dict:
            """The worked examples as questions, without their answers."""
            return {"cases": engine().test_cases()}

        @r.post("/check/score", tags=["check"])
        async def score(body: ScoreIn) -> dict:
            """Score an answer (a saved run or a list of IDs) against a worked example."""
            try:
                return await engine().score_answer(body.example_id, body.run_id, body.curies)
            except KeyError as exc:
                raise HTTPException(404, str(exc)) from exc

        @r.get("/check/knowledge", tags=["check"])
        async def check_knowledge(live: bool = True) -> dict:
            """Are the knowledge files well formed, and is every ID in them real, current and correctly labelled?"""
            from .checks import validate_knowledge

            return await validate_knowledge(engine(), live)

        app.include_router(r)

    # ================================================================ refine route
    if "refine" in settings.routes:
        f = APIRouter(prefix="/refine", tags=["refine"], dependencies=[Depends(require_admin)])

        @f.post("/feedback")
        async def feedback(body: FeedbackIn) -> dict:
            try:
                return await engine().feedback(body.run_id, body.corrections)
            except KeyError as exc:
                raise HTTPException(404, str(exc)) from exc

        @f.post("/runs/{run_id}/confirm")
        def confirm(run_id: str, note: str = "") -> dict:
            try:
                return engine().confirm_run(run_id, note)
            except KeyError as exc:
                raise HTTPException(404, str(exc)) from exc

        @f.post("/runs/{run_id}/promote", response_model=Example)
        def promote(run_id: str, body: PromoteIn):
            try:
                return engine().promote_run(run_id, body.title, body.notes, body.tags)
            except KeyError as exc:
                raise HTTPException(404, str(exc)) from exc

        @f.get("/examples")
        def list_examples() -> dict:
            return {"examples": [e.model_dump() for e in engine().store.list_examples()]}

        @f.get("/examples/{example_id}", response_model=Example)
        def get_example(example_id: str):
            ex = engine().store.get_example(example_id)
            if ex is None:
                raise HTTPException(404, "example not found")
            return ex

        @f.post("/examples", response_model=Example)
        def add_example(body: ExampleIn):
            store = engine().store
            said = body.model_dump() | {"forbidden": body.forbidden or []}
            return store.save_example(Example(id=store.new_example_id(body.title), **said))

        @f.put("/examples/{example_id}", response_model=Example)
        def put_example(example_id: str, body: ExampleIn):
            store = engine().store
            if (old := store.get_example(example_id)) is None:
                raise HTTPException(404, "example not found")
            said = body.model_dump() | {"forbidden": old.forbidden if body.forbidden is None else body.forbidden}
            return store.save_example(Example(id=example_id, **said))

        @f.delete("/examples/{example_id}")
        def delete_example(example_id: str) -> dict:
            return {"deleted": engine().store.delete_example(example_id)}

        @f.get("/guidelines")
        def guidelines() -> dict:
            return {"guidelines": [g.model_dump() for g in engine().store.list_guidelines()]}

        @f.post("/guidelines")
        def add_guideline(body: GuidelineIn) -> dict:
            return engine().store.add_guideline(body.text, list(body.kinds)).model_dump()

        @f.delete("/guidelines/{guideline_id}")
        def remove_guideline(guideline_id: str) -> dict:
            return {"removed": engine().store.remove_guideline(guideline_id)}

        @f.get("/dictionary")
        def dictionary(status: str | None = None) -> dict:
            entries = sorted(engine().store.list_dictionary(status), key=lambda e: -e.count)
            return {"entries": [e.model_dump() for e in entries]}

        @f.post("/dictionary/review")
        def review_entry(body: ReviewIn) -> dict:
            res = engine().review_entry(body.phrase, body.curie, body.verdict, body.note)
            if "error" in res:
                raise HTTPException(404, res["error"])
            return res

        @f.delete("/dictionary")
        def remove_entry(phrase: str, curie: str) -> dict:
            return {"removed": engine().store.remove_entry(phrase, curie)}

        @f.patch("/sources/{source_id}")
        def update_source(source_id: str, body: SourceUpdateIn) -> dict:
            updated = engine().store.update_source(source_id, body.model_dump())
            if updated is None:
                raise HTTPException(404, f"no source '{source_id}'")
            return updated

        @f.post("/evaluate")
        async def evaluate(body: EvaluateIn) -> dict:
            try:
                return await engine().evaluate(body.example_ids)
            except BrainUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc

        app.include_router(f)

    # Last, so every REST route above matches first.
    app.mount("/", mcp_app)
    # With the refine route on and an admin token set, /mcp needs the token too: its tools include the
    # refine ones. Every route only answers allowed host names (DNS-rebinding protection).
    app.add_middleware(TokenGuard, token=settings.admin_token if "refine" in settings.routes else None)
    app.add_middleware(HostGuard, allowed_hosts=settings.allowed_hosts)

    return app
