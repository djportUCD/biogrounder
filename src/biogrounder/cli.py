"""Command line: run the MCP server or REST API, or use the pipeline directly."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import NoReturn

from .config import Settings


def _texts(files: list[str], listed: str | None) -> list[str]:
    """The texts to scan: each file is one text; a JSON file holds a list of texts, or of objects with a 'text'."""
    from pathlib import Path

    named: list[str] = []
    for f in files:  # a pattern in the file name that the shell left as it was (PowerShell, cmd) is expanded here
        name = Path(f).name
        pattern = any(c in name for c in "*?[") and not Path(f).exists()
        found = sorted(str(x) for x in Path(f).parent.glob(name) if x.is_file()) if pattern else [f]
        if not found:
            raise ValueError(f"no file matches {f}")
        named += found

    def read(path: str) -> str:
        try:
            return Path(path).read_text(encoding="utf-8-sig")  # without a byte-order mark
        except OSError as exc:
            raise ValueError(f"cannot read {path}: {exc.strerror}") from exc
        except UnicodeDecodeError as exc:
            raise ValueError(f"{path} is not a text file in UTF-8") from exc

    texts = [read(f) for f in named]
    try:
        items = json.loads(read(listed)) if listed else []
    except json.JSONDecodeError as exc:
        raise ValueError(f"--json: {listed} is not JSON ({exc.msg}, line {exc.lineno})") from exc
    if not isinstance(items, list):
        raise ValueError("--json: the file must hold a list")
    for n, item in enumerate(items, 1):
        text = item.get("text") if isinstance(item, dict) else item
        if not isinstance(text, str):
            raise ValueError(f"--json: item {n} is not a text (a string, or an object with a 'text' string)")
        texts.append(text)
    return texts


# What a script can act on: 3 and 4 are worth another try, 2 and 5 are not until something is changed.
BAD_INPUT, MODEL_FAILED, SOURCE_FAILED, MODEL_SETUP = 2, 3, 4, 5  # argparse also uses 2
EXIT_CODES = """exit codes:
  0  done
  1  an unexpected error, or `validate` found errors
  2  bad input: an unknown option or run, an empty text, a file that cannot be read
  3  the model service failed or did not answer in time; trying again may work
  4  an outside source failed. If an answer was printed, it is incomplete; trying again may complete it
  5  the model cannot be used as it is set up, or will not take this text; trying again gives the same
"""


RECORD_HELP = (
    "keep a record of every model call, outside lookup and wait in runs/records/<run_id>.jsonl "
    "(it holds the text and the whole model requests)"
)


def _stop(code: int, why: object) -> NoReturn:
    print(f"error: {why}", file=sys.stderr)
    sys.exit(code)


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="biogrounder",
        description=__doc__,
        epilog=EXIT_CODES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("mcp", help="run the MCP server")
    m.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    m.add_argument("--host", default="127.0.0.1")
    m.add_argument("--port", type=int, default=8765)
    m.add_argument("--routes", help="comma list: analyze,refine (default: both)")

    a = sub.add_parser("api", help="run the REST API")
    a.add_argument("--host", default="127.0.0.1")
    a.add_argument("--port", type=int, default=8000)
    a.add_argument("--routes", help="comma list: analyze,refine (default: both)")

    an = sub.add_parser("analyze", help="analyze a text (needs a server-side model; see `llm`)")
    an.add_argument("text", help="the description, or - to read stdin")
    an.add_argument("--focus")

    rf = sub.add_parser("refer", help="what does this description refer to? (full answer needs a server-side model)")
    rf.add_argument("text", help="the description, or - to read stdin")
    rf.add_argument("--focus")

    for one in (an, rf):
        one.add_argument("--record", action="store_true", help=RECORD_HELP)

    idf = sub.add_parser("identify", help="find IDs written in a text (OMIM, ICD-10, rsIDs, CAS, ...) and resolve them")
    idf.add_argument("text", help="the text, or - to read stdin")

    cn = sub.add_parser("connect", help="literature connections (PubTator3) between IDs or a saved run's terms")
    cn.add_argument("ids", nargs="*", help="IDs such as NCBIGene:1756 MONDO:0010679")
    cn.add_argument("--run", help="a saved run_id instead of IDs")

    nb = sub.add_parser(
        "neighbours", help="one hop out in the literature: what genes/diseases/chemicals an ID is connected to"
    )
    nb.add_argument("id", help="e.g. MONDO:0009061")
    nb.add_argument("--kind", default="gene", choices=["gene", "disease", "chemical"], help="what to look for")
    nb.add_argument("--relation", help="only this relation type, e.g. treat or cause")
    nb.add_argument("--limit", type=int, default=10)

    g = sub.add_parser("ground", help="look up candidates for one concept")
    g.add_argument("text")
    g.add_argument("--kind", default="disease")
    g.add_argument("--ontologies", help="comma list, overrides the kind's defaults")

    lk = sub.add_parser("lookup", help="details for one ID, e.g. MONDO:0010679")
    lk.add_argument("curie")

    sub.add_parser("evaluate", help="score the brain against knowledge/examples (needs a server-side model)")
    bm = sub.add_parser(
        "benchmark",
        help="score grounding against a public expert-annotated corpus (BC5CDR or CRAFT; downloaded on first use)",
    )
    bm.add_argument("corpus", choices=["bc5cdr", "craft"])
    bm.add_argument(
        "--mode",
        choices=["normalize", "full"],
        default="normalize",
        help="normalize: ground each annotated phrase (no model needed); full: analyse whole documents (needs a model)",
    )
    bm.add_argument("--split", choices=["train", "dev", "test"], default="test")
    bm.add_argument("--mentions", type=int, default=200, help="normalize: distinct phrases to ground")
    bm.add_argument("--docs", type=int, default=5, help="CRAFT articles to read; full: documents to analyse")
    bm.add_argument("--ontologies", nargs="*", help="CRAFT: CHEBI CL GO_BP GO_CC GO_MF MONDO NCBITaxon UBERON")
    bm.add_argument("--max-chars", type=int, default=20000, help="full: characters of each document to analyse")
    bm.add_argument("--out", help="also write the report to this JSON file")
    va = sub.add_parser("validate", help="check the knowledge files; exits 1 on errors (CI runs this on pull requests)")
    va.add_argument("--offline", action="store_true", help="only check the files' format, not the IDs")
    sm = sub.add_parser("scan-many", help="queue many texts for the slow text scan in one job (no model is asked)")
    sm.add_argument("files", nargs="*", help="text files, one text each")
    sm.add_argument("--json", help="a JSON file holding a list of texts, or of objects with a 'text'")
    sm.add_argument("--wait", type=float, default=30, help="seconds to wait for the job")
    co = sub.add_parser("complete", help="take the finished outside text scan into a saved run (no model is asked)")
    co.add_argument("run", help="a saved run_id")
    co.add_argument("--wait", type=float, default=30, help="seconds to wait for a scan that is still running")
    co.add_argument("--record", action="store_true", help=RECORD_HELP)
    rt = sub.add_parser("retry", help="ask again the outside lookups of saved runs that got no answer (no model)")
    rt.add_argument("runs", nargs="*", help="saved run_ids")
    rt.add_argument(
        "--all",
        action="store_true",
        help="every saved run with a lookup a retry can redo, or marked auto with possibly missed terms",
    )
    rt.add_argument("--wait", type=float, default=30, help="seconds to wait for a text scan that is still running")
    rt.add_argument("--record", action="store_true", help=RECORD_HELP)
    ch = sub.add_parser(
        "check", help="the backward check: does the text support each chosen ID? (a run, or text + IDs)"
    )
    ch.add_argument("ids", nargs="*", help="IDs chosen for --text")
    ch.add_argument("--run", help="a saved run_id")
    ch.add_argument("--text", help="the text, or - to read stdin")
    cs = sub.add_parser("consistency", help="do the grounded terms agree with curated knowledge? (a run, or IDs)")
    cs.add_argument("ids", nargs="*")
    cs.add_argument("--run")
    ex = sub.add_parser(
        "export",
        help="write a saved run as a KGX graph (<out>_nodes.jsonl, <out>_edges.jsonl), a GA4GH Phenopacket "
        "(<out>.phenopacket.json) or OMOP SOURCE_TO_CONCEPT_MAP rows (<out>.source_to_concept_map.tsv)",
    )
    ex.add_argument("run")
    ex.add_argument("--format", choices=["kgx", "phenopacket", "omop"], default="kgx")
    ex.add_argument("--out", help="file prefix (default: the run_id)")
    ex.add_argument("--athena", help="omop: your Athena vocabulary folder (CONCEPT.csv, CONCEPT_RELATIONSHIP.csv)")
    sm = sub.add_parser("schemas", help="write JSON Schemas for the knowledge files (for editors and CI)")
    sm.add_argument("--out", default="schemas")
    sc = sub.add_parser("score", help="score an answer to a worked example: a saved run or a list of IDs")
    sc.add_argument("example")
    sc.add_argument("ids", nargs="*")
    sc.add_argument("--run")
    sh = sub.add_parser(
        "share", help="draft one suggestion for the project from what you improved locally (nothing is sent)"
    )
    sh.add_argument("--by", default="", help="who drafted it (optional)")
    up = sub.add_parser(
        "update-knowledge",
        help="add what the installed release has that this knowledge folder never had (nothing of yours is changed)",
    )
    up.add_argument("--dry-run", action="store_true", help="show what would be added, and add nothing")
    sub.add_parser("status", help="show configuration")

    sub.add_parser("sources", help="list the outside sources and whether each is active")
    ask = sub.add_parser("ask", help="ask one outside source, e.g. ask pubtator Nrf2 --kind gene")
    ask.add_argument("source")
    ask.add_argument("query")
    ask.add_argument("--kind", default="other")
    ask.add_argument("--limit", type=int, default=5)

    lm = sub.add_parser("llm", help="which model providers can do the reasoning, and the models a server offers")
    lsub = lm.add_subparsers(dest="llm_cmd", required=True)
    lsub.add_parser("list", help="providers, whether a key is stored, and which one is in use")
    lsub.add_parser("models", help="the models the configured provider offers (spends no tokens)")

    k = sub.add_parser(
        "keys", help="store API keys for outside sources and model providers (kept in your system credential store)"
    )
    ksub = k.add_subparsers(dest="keys_cmd", required=True)
    ks = ksub.add_parser("set", help="store a key; asks for it with hidden input")
    ks.add_argument("source")
    ks.add_argument("--stdin", action="store_true", help="read the key from standard input instead of prompting")
    ksub.add_parser("list", help="which sources have a key, and where it is kept (never shows the key)")
    kr = ksub.add_parser("remove", help="forget a stored key")
    kr.add_argument("source")

    args = p.parse_args(argv)
    import logging

    from .security import quiet_http_logs

    quiet_http_logs()
    logging.getLogger("anthropic").setLevel(logging.WARNING)
    settings = Settings()
    settings.record = settings.record or getattr(args, "record", False)
    if getattr(args, "routes", None):
        settings.routes = tuple(r.strip() for r in args.routes.split(",") if r.strip())

    if args.cmd == "mcp":
        from .mcp_server import build_server

        server = build_server(settings)
        if args.transport == "stdio":
            server.run("stdio")
        else:
            import uvicorn

            from .mcp_server import transport_security
            from .security import HostGuard, TokenGuard

            app = server.streamable_http_app(transport_security=transport_security(settings), host=args.host)
            token = settings.admin_token if "refine" in settings.routes else None
            if token is None and "refine" in settings.routes and args.host not in ("127.0.0.1", "localhost", "::1"):
                print(
                    "warning: the refine tools (which change the knowledge files) are open to anyone who can reach "
                    f"{args.host}:{args.port}. Set BIOGROUNDER_ADMIN_TOKEN, or BIOGROUNDER_ROUTES=analyze.",
                    file=sys.stderr,
                )
            uvicorn.run(HostGuard(TokenGuard(app, token), settings.allowed_hosts), host=args.host, port=args.port)
        return

    if args.cmd == "keys":
        _keys(args, settings)
        return

    if args.cmd == "schemas":
        from pathlib import Path

        from .checks import write_schemas

        for path in write_schemas(Path(args.out)):
            print(path)
        return

    if args.cmd == "llm":
        asyncio.run(_llm(args, settings))
        return

    if args.cmd == "api":
        import uvicorn

        from .api import create_app

        uvicorn.run(create_app(settings), host=args.host, port=args.port)
        return

    import httpx

    from .brain import BrainError
    from .pipeline import BrainUnavailable
    from .sources import SourceError

    try:
        code = asyncio.run(_run_command(args, settings))
    except BrainError as exc:
        _stop(MODEL_FAILED if exc.retry else MODEL_SETUP, exc)
    except BrainUnavailable as exc:
        _stop(MODEL_SETUP, exc)
    except SourceError as exc:
        _stop(SOURCE_FAILED, exc)
    except httpx.HTTPError as exc:
        _stop(SOURCE_FAILED, f"an outside source did not answer ({type(exc).__name__}: {exc})")
    except (KeyError, ValueError) as exc:
        _stop(BAD_INPUT, exc.args[0] if isinstance(exc, KeyError) and exc.args else exc)
    if code:
        sys.exit(code)


async def _run_command(args, settings: Settings) -> int:
    """Do what was asked and give the exit code."""
    from .models import Mention
    from .pipeline import Engine

    def answered(ok: bool, what: str) -> int:
        if ok:
            return 0
        print(f"an outside source failed: {what}", file=sys.stderr)
        return SOURCE_FAILED

    partial = "the answer above is incomplete"

    engine = Engine(settings)
    try:
        if args.cmd == "status":
            _print(engine.status())
        elif args.cmd == "update-knowledge":
            from . import seeding

            _print(seeding.bring_up_to_date(engine.store.root, dry_run=args.dry_run))
        elif args.cmd == "analyze":
            text = sys.stdin.read() if args.text == "-" else args.text
            res = await engine.analyze(text, focus=args.focus)
            _print(res.model_dump())
            return answered(not res.incomplete, f"{partial} (see review_reasons)")
        elif args.cmd == "refer":
            text = sys.stdin.read() if args.text == "-" else args.text
            out = await engine.what_does_this_refer_to(text, args.focus)
            _print(out)
            return answered(not out.get("incomplete"), f"{partial} (see review_reasons)")
        elif args.cmd == "identify":
            out = await engine.identify(sys.stdin.read() if args.text == "-" else args.text)
            _print(out)
            unknown = [i["id"] for i in out["identifiers"] if i.get("warnings") and not i.get("refers_to")]
            return answered(not unknown, ", ".join(unknown))
        elif args.cmd == "connect":
            out = await (engine.connect_run(args.run) if args.run else engine.literature_for_ids(args.ids))
            _print(out)
            return answered(not out.get("warnings"), f"{partial} (see warnings)")
        elif args.cmd == "neighbours":
            out = await engine.literature_neighbours(args.id, args.kind, args.relation, args.limit)
            _print(out)
            return answered(out.get("answered", True) and not out.get("warnings"), out.get("error", "see warnings"))
        elif args.cmd == "ground":
            onts = args.ontologies.split(",") if args.ontologies else None
            [g] = await engine.ground([Mention(text=args.text, kind=args.kind, query=args.text)], onts)
            shown = {"curie", "label", "ontology", "score", "prior"}
            # matched_as: the shorter form of the phrase that found the term, which is then broader than it.
            # by_gene: the gene the phrase names, which Monarch says causes this disease.
            extra = ("matched_as", "by_gene", "counterpart_of")
            _print([c.model_dump(include=shown | {x for x in extra if getattr(c, x)}) for c in g.candidates])
            return answered(not g.warnings, "; ".join(g.warnings))
        elif args.cmd == "lookup":
            t = await engine.resolve(args.curie)
            _print(t.model_dump() if t else {"error": "not found"})
        elif args.cmd == "sources":
            for s in engine.list_sources():
                state = "active" if s["active"] else f"inactive: {s['reason']}"
                print(f"{s['id']:15} {state}")
                print(f"    {s.get('helps_with', '')}")
                if s.get("how_to_enable"):
                    print(f"    -> {s['how_to_enable']['how_to_get_a_key']}")
                    print(f"    -> then run: {s['how_to_enable']['store_it']}")
        elif args.cmd == "ask":
            out = await engine.ask_source(args.source, args.query, args.kind, args.limit)
            _print(out)
            if "error" in out and "answered" not in out:  # no such source, or one that is not active
                return BAD_INPUT
            return answered(out.get("answered", True), out.get("error", ""))
        elif args.cmd == "share":
            from . import __version__, checks

            store = engine.store
            repo = store.config.get("contribute", {}).get("repository", checks.DEFAULT_REPOSITORY)
            _print(checks.share_improvements(store.root, repo, args.by, __version__))
        elif args.cmd == "evaluate":
            _print(await engine.evaluate())
        elif args.cmd == "benchmark":
            from pathlib import Path

            from .benchmarks import run_benchmark

            report = await run_benchmark(
                engine,
                args.corpus,
                args.mode,
                args.split,
                args.docs,
                args.mentions,
                args.ontologies,
                args.max_chars,
            )
            if args.out:
                Path(args.out).write_bytes(json.dumps(report, indent=2).encode("utf-8"))  # noqa: ASYNC240
            _print(report)
        elif args.cmd == "validate":
            from .checks import validate_knowledge

            res = await validate_knowledge(engine, live=not args.offline)
            for e in res["errors"]:
                print(f"ERROR   {e}")
            for w in res["warnings"]:
                print(f"warning {w}")
            print(
                f"{res['ids']} IDs, {res['ids_checked_live']} checked live: "
                f"{len(res['errors'])} errors, {len(res['warnings'])} warnings"
            )
            if res["errors"]:
                return 1
        elif args.cmd == "scan-many":
            out = await engine.scan_many(_texts(args.files, args.json), args.wait)
            _print(out)
            return answered(out["status"] != "failed", "some texts were not scanned (see results)")
        elif args.cmd == "complete":
            out = await engine.complete_run(args.run, args.wait)
            _print(out)
            return answered(not out.get("warnings"), "a text annotator (see warnings)")
        elif args.cmd == "retry":
            ids = list(dict.fromkeys([*args.runs, *(engine.store.runs_to_retry() if args.all else [])]))
            if not ids and not args.all:
                raise ValueError("name a saved run_id, or use --all")
            if len(ids) == 1 and not args.all:
                done = [await engine.retry_run(ids[0], args.wait)]
                _print(done[0])
            else:  # one run that cannot be read does not stop the others
                done, errors = [], []
                for r in ids:
                    try:
                        done.append(await engine.retry_run(r, args.wait))
                    except (KeyError, ValueError) as exc:
                        errors.append({"run_id": r, "error": str(exc.args[0] if exc.args else exc)[:300]})
                left = [d["run_id"] for d in done if d["still_failing"]]
                _print(
                    {"retried": len(done), "still_failing": left, "runs": done} | ({"errors": errors} if errors else {})
                )
                if errors and not left:
                    print(f"{len(errors)} run(s) could not be retried (see errors)", file=sys.stderr)
                    return BAD_INPUT
            return answered(
                not any(d["still_failing"] for d in done), "a source still did not answer (see still_failing)"
            )
        elif args.cmd == "check":
            text = sys.stdin.read() if args.text == "-" else args.text
            _print(await engine.check_support(args.run, text, args.ids))
        elif args.cmd == "export":
            from pathlib import Path

            run = engine.store.get_run(args.run)
            if run is None:
                raise KeyError(f"run {args.run} not found")
            prefix = args.out or args.run
            if args.format == "phenopacket":
                from .phenopacket import run_to_phenopacket

                out = run_to_phenopacket(run)
                path = Path(f"{prefix}.phenopacket.json")
                path.write_bytes(json.dumps(out["phenopacket"], indent=2).encode("utf-8"))  # noqa: ASYNC240
                print(path)
                for item in out["left_out"]:
                    print(f"left out {item['id']} ({item['mention']}): {item['why']}", file=sys.stderr)
            elif args.format == "omop":
                from .omop import map_with_athena, run_to_omop, to_csv

                out = run_to_omop(run)
                if args.athena:
                    out = map_with_athena(out, Path(args.athena))
                path = Path(f"{prefix}.source_to_concept_map.tsv")
                path.write_bytes(to_csv(out["source_to_concept_map"]).encode("utf-8"))
                print(f"{path} ({len(out['source_to_concept_map'])} rows). {out['note']}")
            else:
                from .export import as_jsonl, run_to_kgx

                graph = run_to_kgx(run)
                for part in ("nodes", "edges"):
                    path = Path(f"{prefix}_{part}.jsonl")
                    path.write_bytes(as_jsonl(graph[part]).encode("utf-8"))
                    print(f"{path} ({len(graph[part])} {part})")
        elif args.cmd == "consistency":
            _print(await engine.check_consistency(args.run, args.ids))
        elif args.cmd == "score":
            _print(await engine.score_answer(args.example, args.run, args.ids))
        return 0
    finally:
        if engine.last_record is not None:
            print(f"record of this run: {engine.last_record}", file=sys.stderr)
        await engine.aclose()


def _keys(args, settings: Settings) -> None:
    import getpass

    from . import credentials
    from .brain import PROVIDERS
    from .knowledge import KnowledgeStore
    from .sources import SourceSpec

    store = KnowledgeStore(settings.knowledge_dir)
    specs = {s.id: s for s in (SourceSpec(**raw) for raw in store.list_sources_raw())}
    providers = {p.id: p for p in PROVIDERS.values() if p.key_env}
    if args.keys_cmd == "list":
        for s in specs.values():
            if s.key:
                _, where = credentials.get_key(s.id, s.key.env)
                need = "required" if s.key.required else "optional"
                print(f"{s.id:18} {'stored in ' + where if where else 'no key'} ({need})")
        for p in providers.values():
            _, where = credentials.get_key(p.id, p.key_env)
            print(f"{p.id:18} {'stored in ' + where if where else 'no key'} (model provider)")
        return
    if args.source in providers and args.source not in specs:
        p = providers[args.source]
        if args.keys_cmd == "remove":
            print("removed" if credentials.delete_key(p.id) else "no stored key")
            return
        if p.how_to_get:
            print(f"{p.name}: get a key at {p.how_to_get}")
        value = sys.stdin.readline() if args.stdin else getpass.getpass(f"Paste the {p.id} API key (input hidden): ")
        if not value.strip():
            _stop(BAD_INPUT, "No key entered; nothing stored.")
        where = credentials.set_key(p.id, value)
        print(
            f"Stored the {p.id} key in the {where}. Use it with BIOGROUNDER_BRAIN={p.id}, "
            "then restart the MCP server or API."
        )
        return
    spec = specs.get(args.source)
    if spec is None or not spec.key:
        _stop(
            BAD_INPUT,
            f"'{args.source}' is not a source or model provider that uses a key. Choose from: "
            + ", ".join([*(s.id for s in specs.values() if s.key), *providers]),
        )
    if args.keys_cmd == "remove":
        print("removed" if credentials.delete_key(spec.id) else "no stored key")
        return
    if spec.key.how_to_get:
        print(f"{spec.name}: {spec.key.how_to_get}")
    value = sys.stdin.readline() if args.stdin else getpass.getpass(f"Paste the {spec.id} API key (input hidden): ")
    if not value.strip():
        _stop(BAD_INPUT, "No key entered; nothing stored.")
    where = credentials.set_key(spec.id, value)
    print(f"Stored the {spec.id} key in the {where}. Restart the MCP server or API to use it.")


async def _llm(args, settings: Settings) -> None:
    from . import credentials
    from .brain import PROVIDERS, BrainError, OpenAICompatibleBrain, make_brain

    if args.llm_cmd == "list":
        print(f"in use: {settings.brain}" + (f" (model {settings.model})" if settings.model else ""))
        print("client             the AI app calling the MCP server reasons (its own subscription); no key here")
        for p in PROVIDERS.values():
            if p.local:
                need = f"local, no key ({settings.llm_url or p.base_url})"
            else:
                _, where = credentials.get_key(p.id, p.key_env) if p.key_env else (None, None)
                need = f"key stored in {where}" if where else f"no key (keys set {p.id})"
            print(f"{p.id:18} {p.name}: {need}")
        return
    try:
        brain = make_brain(settings)
    except BrainError as exc:
        _stop(MODEL_FAILED if exc.retry else MODEL_SETUP, exc)
    if brain is None:
        _stop(MODEL_SETUP, "The brain is 'client': the calling AI reasons. Set BIOGROUNDER_BRAIN to a provider first.")
    try:
        if isinstance(brain, OpenAICompatibleBrain):
            for m in await brain.models():
                print(m)
        else:
            print(
                "Claude models are listed at https://docs.anthropic.com/en/docs/about-claude/models "
                f"(in use: {brain.model_name})"
            )
    except BrainError as exc:
        _stop(MODEL_FAILED if exc.retry else MODEL_SETUP, exc)
    finally:
        await brain.aclose()


if __name__ == "__main__":
    main()
