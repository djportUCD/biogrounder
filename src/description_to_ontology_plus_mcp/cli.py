"""Command line: run the MCP server or REST API, or use the pipeline directly."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from .config import Settings


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="description-to-ontology-plus-mcp", description=__doc__)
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

    an = sub.add_parser("analyze", help="analyze a text (needs ANTHROPIC_API_KEY)")
    an.add_argument("text", help="the description, or - to read stdin")
    an.add_argument("--focus")

    rf = sub.add_parser("refer", help="what does this description refer to? (full answer needs ANTHROPIC_API_KEY)")
    rf.add_argument("text", help="the description, or - to read stdin")
    rf.add_argument("--focus")

    idf = sub.add_parser("identify", help="find IDs written in a text (OMIM, ICD-10, rsIDs, CAS, ...) and resolve them")
    idf.add_argument("text", help="the text, or - to read stdin")

    cn = sub.add_parser("connect", help="literature connections (PubTator3) between IDs or a saved run's terms")
    cn.add_argument("ids", nargs="*", help="IDs such as NCBIGene:1756 MONDO:0010679")
    cn.add_argument("--run", help="a saved run_id instead of IDs")

    nb = sub.add_parser("neighbours", help="one hop out in the literature: what genes/diseases/chemicals an ID is connected to")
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

    sub.add_parser("evaluate", help="score the brain against knowledge/examples (needs ANTHROPIC_API_KEY)")
    sub.add_parser("status", help="show configuration")

    sub.add_parser("sources", help="list the outside sources and whether each is active")
    ask = sub.add_parser("ask", help="ask one outside source, e.g. ask pubtator Nrf2 --kind gene")
    ask.add_argument("source")
    ask.add_argument("query")
    ask.add_argument("--kind", default="other")
    ask.add_argument("--limit", type=int, default=5)

    k = sub.add_parser("keys", help="store API keys for outside sources (kept in your system credential store)")
    ksub = k.add_subparsers(dest="keys_cmd", required=True)
    ks = ksub.add_parser("set", help="store a key; asks for it with hidden input")
    ks.add_argument("source")
    ks.add_argument("--stdin", action="store_true", help="read the key from standard input instead of prompting")
    ksub.add_parser("list", help="which sources have a key, and where it is kept (never shows the key)")
    kr = ksub.add_parser("remove", help="forget a stored key")
    kr.add_argument("source")

    args = p.parse_args(argv)
    import logging

    for noisy in ("httpx", "httpx2", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    settings = Settings()
    if getattr(args, "routes", None):
        settings.routes = tuple(r.strip() for r in args.routes.split(",") if r.strip())

    if args.cmd == "mcp":
        from .mcp_server import build_server

        server = build_server(settings)
        if args.transport == "stdio":
            server.run("stdio")
        else:
            server.run("streamable-http", host=args.host, port=args.port)
        return

    if args.cmd == "keys":
        _keys(args, settings)
        return

    if args.cmd == "api":
        import uvicorn

        from .api import create_app

        uvicorn.run(create_app(settings), host=args.host, port=args.port)
        return

    asyncio.run(_run_command(args, settings))


async def _run_command(args, settings: Settings) -> None:
    from .models import Mention
    from .pipeline import BrainUnavailable, Engine

    engine = Engine(settings)
    try:
        if args.cmd == "status":
            _print(engine.status())
        elif args.cmd == "analyze":
            text = sys.stdin.read() if args.text == "-" else args.text
            try:
                _print((await engine.analyze(text, focus=args.focus)).model_dump())
            except BrainUnavailable as exc:
                sys.exit(str(exc))
        elif args.cmd == "refer":
            text = sys.stdin.read() if args.text == "-" else args.text
            _print(await engine.what_does_this_refer_to(text, args.focus))
        elif args.cmd == "identify":
            _print(await engine.identify(sys.stdin.read() if args.text == "-" else args.text))
        elif args.cmd == "connect":
            if args.run:
                _print(await engine.connect_run(args.run))
            else:
                _print(await engine.literature_for_ids(args.ids))
        elif args.cmd == "neighbours":
            _print(await engine.literature_neighbours(args.id, args.kind, args.relation, args.limit))
        elif args.cmd == "ground":
            onts = args.ontologies.split(",") if args.ontologies else None
            [g] = await engine.ground([Mention(text=args.text, kind=args.kind, query=args.text)], onts)
            _print([c.model_dump(include={"curie", "label", "ontology", "score", "prior"}) for c in g.candidates])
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
            _print(await engine.ask_source(args.source, args.query, args.kind, args.limit))
        elif args.cmd == "evaluate":
            _print(await engine.evaluate())
    finally:
        await engine.aclose()


def _keys(args, settings: Settings) -> None:
    import getpass

    from . import credentials
    from .knowledge import KnowledgeStore
    from .sources import SourceSpec

    store = KnowledgeStore(settings.knowledge_dir)
    specs = {s.id: s for s in (SourceSpec(**raw) for raw in store.list_sources_raw())}
    if args.keys_cmd == "list":
        for s in specs.values():
            if s.key:
                _, where = credentials.get_key(s.id, s.key.env)
                need = "required" if s.key.required else "optional"
                print(f"{s.id:15} {'stored in ' + where if where else 'no key'} ({need})")
        return
    spec = specs.get(args.source)
    if spec is None or not spec.key:
        sys.exit(f"'{args.source}' is not a source that uses a key. Sources with keys: "
                 + ", ".join(s.id for s in specs.values() if s.key))
    if args.keys_cmd == "remove":
        print("removed" if credentials.delete_key(spec.id) else "no stored key")
        return
    if spec.key.how_to_get:
        print(f"{spec.name}: {spec.key.how_to_get}")
    value = sys.stdin.readline() if args.stdin else getpass.getpass(f"Paste the {spec.id} API key (input hidden): ")
    if not value.strip():
        sys.exit("No key entered; nothing stored.")
    where = credentials.set_key(spec.id, value)
    print(f"Stored the {spec.id} key in the {where}. Restart the MCP server or API to use it.")


if __name__ == "__main__":
    main()
