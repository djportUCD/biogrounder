"""Are the links and pinned versions still current? Run weekly by .github/workflows/upstream.yml.

    python scripts/check_upstream.py                 # report only; exits 1 if anything needs attention
    python scripts/check_upstream.py --fix           # also rewrite moved links and bump pinned versions
    python scripts/check_upstream.py --report r.md   # write the report as Markdown too

Links: every http(s) link in the Markdown files and in knowledge/sources.yaml. A link that answers
301/308 (moved permanently) to a working page is rewritten by --fix; a 404/410 is reported as broken for
a person to fix. A site that refuses robots (401/403/429), times out or errors (5xx) is listed as
"could not check" and does not fail the run. Persistent identifiers (doi.org, purl, w3id, identifiers.org)
are meant to redirect and are never rewritten.

Pins: the CRAFT corpus release (benchmarks.py) and the uv image (Containerfile) against their latest
GitHub releases. Python packages and GitHub Actions are kept current by Dependabot instead.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[1]
DOCS = sorted({*ROOT.glob("*.md"), *ROOT.glob("docs/**/*.md"), *ROOT.glob(".github/**/*.md")})
SOURCES = ROOT / "knowledge" / "sources.yaml"
URL = re.compile(r"https?://[^\s<>()\"'`\]|]+")
CODE_BLOCK = re.compile(r"```.*?```", re.S)
CODE_SPAN = re.compile(r"`[^`\n]*`")
INDEX_PAGES = ("index.html", "index.htm", "index.shtml", "index.php")
SKIP_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "example.com", "example.org", "evil.example"}
PERSISTENT = ("doi.org", "purl.obolibrary.org", "w3id.org", "identifiers.org", "n2t.net", "bioregistry.io")
UNSURE = {401, 403, 405, 406, 418, 429}
AGENT = "link-check/1.0 (python-httpx)"

PINS = [
    # (label, file, regex whose group 1 is the version, GitHub repo, prefix the file writes before the number)
    ("CRAFT corpus", ROOT / "src/biogrounder/benchmarks.py", r'CRAFT_VERSION = "(v[\d.]+)"', "lhunter-lab/CRAFT", "v"),
    ("uv (container build)", ROOT / "Containerfile", r"ghcr\.io/astral-sh/uv:([\d.]+)", "astral-sh/uv", ""),
]


def _texts() -> list[tuple[Path, str]]:
    """The Markdown files, and the `docs:` lines of sources.yaml (its `url:` lines are API bases that need not
    answer on their own; the live tests check those sources properly)."""
    out = []
    for p in DOCS:
        text = CODE_BLOCK.sub("", p.read_text(encoding="utf-8"))  # commands and settings, not links
        out.append((p, CODE_SPAN.sub("", text)))
    docs = [ln for ln in SOURCES.read_text(encoding="utf-8").splitlines() if ln.strip().startswith("docs:")]
    return [*out, (SOURCES, "\n".join(docs))]


def collect_links() -> dict[str, set[Path]]:
    found: dict[str, set[Path]] = {}
    for path, text in _texts():
        for raw in URL.findall(text):
            url = raw.rstrip(".,;:*_")
            host = urlsplit(url).hostname or ""
            if "{" in url or "$" in url or host in SKIP_HOSTS or host.endswith(".example"):
                continue
            found.setdefault(url, set()).add(path)
    return found


async def _status(client: httpx.AsyncClient, method: str, url: str) -> httpx.Response:
    """The response's status and headers, without downloading the body (some links are large files)."""
    r = await client.send(client.build_request(method, url), stream=True)
    await r.aclose()
    return r


async def check_doi(client: httpx.AsyncClient, url: str) -> tuple[str, str]:
    """Is the DOI registered? Asked of the DOI resolver itself: publishers' landing pages refuse robots."""
    doi = urlsplit(url).path.lstrip("/")
    try:
        r = await client.get(f"https://doi.org/api/handles/{doi}")
    except httpx.HTTPError as exc:
        return "unsure", type(exc).__name__
    if r.status_code == 200 and r.json().get("responseCode") == 1:
        return "ok", ""
    if r.status_code == 404:
        return "broken", "DOI not registered"
    return "unsure", f"DOI resolver HTTP {r.status_code}"


async def check_link(client: httpx.AsyncClient, url: str) -> tuple[str, str]:
    """('ok' | 'moved' | 'broken' | 'unsure', detail). 'moved' detail is the new URL."""
    persistent = urlsplit(url).hostname in PERSISTENT
    if urlsplit(url).hostname == "doi.org":
        return await check_doi(client, url)
    try:
        first = None
        current = url
        for _ in range(10):
            r = await _status(client, "HEAD", current)
            if r.status_code in UNSURE | {404, 501} or r.status_code >= 500:
                r = await _status(client, "GET", current)  # some servers answer HEAD badly
            first = first or r
            if r.is_redirect:
                current = str(r.next_request.url) if r.next_request else r.headers.get("location", "")
                continue
            break
        else:
            return "broken", "too many redirects"
    except httpx.HTTPError as exc:
        return "unsure", type(exc).__name__
    code = r.status_code
    if code in (404, 410):
        return "broken", f"HTTP {code}" + (f" (after redirect to {current})" if current != url else "")
    if code in UNSURE or code >= 500:
        return "unsure", f"HTTP {code}"
    if code >= 400:
        return "broken", f"HTTP {code}"
    if (
        first is not None
        and first.status_code in (301, 308)
        and not persistent
        and current.rstrip("/") != url.rstrip("/")
        and current not in {url.rstrip("/") + "/" + page for page in INDEX_PAGES}  # not just .../index.html
    ):
        if urlsplit(url).path.strip("/") and not urlsplit(current).path.strip("/"):
            return "broken", f"redirects to the site's home page ({current})"  # the page itself is gone
        return "moved", current
    return "ok", ""


async def check_links(links: dict[str, set[Path]]) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {"ok": [], "moved": [], "broken": [], "unsure": []}
    sem = asyncio.Semaphore(8)
    async with httpx.AsyncClient(timeout=25, headers={"User-Agent": AGENT}, follow_redirects=False) as client:

        async def one(url: str) -> None:
            async with sem:
                status, detail = await check_link(client, url)
                out[status].append((url, detail))

        await asyncio.gather(*(one(u) for u in links))
    for v in out.values():
        v.sort()
    return out


async def latest_release(client: httpx.AsyncClient, repo: str) -> str | None:
    r = await client.get(f"https://api.github.com/repos/{repo}/releases/latest")
    if r.status_code == 200:
        return r.json().get("tag_name")
    r = await client.get(f"https://api.github.com/repos/{repo}/tags", params={"per_page": 1})
    return r.json()[0]["name"] if r.status_code == 200 and r.json() else None


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", version))


async def check_pins() -> list[tuple[str, Path, str, str, str]]:
    """(label, file, pinned, latest, text to write) for each pin that is behind."""
    headers = {"User-Agent": AGENT, "Accept": "application/vnd.github+json"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    behind = []
    async with httpx.AsyncClient(timeout=25, headers=headers) as client:
        for label, path, pattern, repo, prefix in PINS:
            m = re.search(pattern, path.read_text(encoding="utf-8"))
            if not m:
                behind.append((label, path, "?", "?", f"pattern {pattern!r} no longer matches {path.name}"))
                continue
            latest = await latest_release(client, repo)
            if latest and _key(latest) > _key(m.group(1)):
                behind.append((label, path, m.group(1), latest, prefix + latest.lstrip("v")))
    return behind


def apply_fixes(links: dict[str, set[Path]], moved: list[tuple[str, str]], pins: list) -> list[str]:
    changed = []
    for old, new in moved:
        for path in links[old]:
            text = path.read_text(encoding="utf-8")
            text2 = re.sub(re.escape(old) + r"(?![\w/\-.%~?=&#])", lambda _m, new=new: new, text)
            if text2 != text:
                path.write_bytes(text2.encode("utf-8"))
                changed.append(f"{path.relative_to(ROOT)}: {old} -> {new}")
    for label, path, pinned, _latest, write in pins:
        if pinned == "?":
            continue
        _, _, pattern, *_ = next(p for p in PINS if p[0] == label)
        text = path.read_text(encoding="utf-8")
        m = re.search(pattern, text)
        text = text[: m.start(1)] + write + text[m.end(1) :]
        path.write_bytes(text.encode("utf-8"))
        changed.append(f"{path.relative_to(ROOT)}: {label} {pinned} -> {write}")
    return changed


def report(results, pins, changed, fixed: bool) -> str:
    lines = ["## Upstream check", ""]
    total = sum(len(v) for v in results.values())
    lines.append(
        f"{total} links: {len(results['ok'])} fine, {len(results['moved'])} moved, "
        f"{len(results['broken'])} broken, {len(results['unsure'])} could not be checked."
    )
    if results["broken"]:
        lines += ["", "### Broken links (a person needs to find the new address)", ""]
        lines += [f"- {u} - {d}" for u, d in results["broken"]]
    if results["moved"]:
        lines += ["", "### Moved permanently" + (" (rewritten)" if fixed else " (`--fix` rewrites these)"), ""]
        lines += [f"- {u} -> {d}" for u, d in results["moved"]]
    if pins:
        lines += ["", "### Newer releases of pinned versions" + (" (bumped)" if fixed else ""), ""]
        lines += [f"- {label} ({p.relative_to(ROOT)}): {old} -> {new}" for label, p, old, new, _ in pins]
    if results["unsure"]:
        lines += ["", "<details><summary>Could not check (robots refused, timeouts, server errors)</summary>", ""]
        lines += [f"- {u} - {d}" for u, d in results["unsure"]]
        lines += ["", "</details>"]
    if changed:
        lines += ["", "### Files changed", ""] + [f"- {c}" for c in changed]
    return "\n".join(lines) + "\n"


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--fix", action="store_true", help="rewrite moved links and bump pinned versions")
    ap.add_argument("--report", help="also write the report to this Markdown file")
    args = ap.parse_args()

    links = collect_links()
    results, pins = await asyncio.gather(check_links(links), check_pins())
    changed = apply_fixes(links, results["moved"], pins) if args.fix else []
    text = report(results, pins, changed, args.fix)
    sys.stdout.write(text)
    if args.report:
        Path(args.report).write_bytes(text.encode("utf-8"))  # noqa: ASYNC240
    return 1 if results["broken"] or results["moved"] or pins else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
