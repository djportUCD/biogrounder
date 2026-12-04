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
URL = re.compile(r"https?://(?:[^\s<>()\"'`\]|]|\([^\s<>()\"'`]*\))+")  # balanced (...) stay in the URL
TRAILING = ".,;:*_"  # punctuation after a URL in prose, not part of it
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


def _checked_regions(path: Path, text: str) -> list[tuple[int, int]]:
    """Where links are checked (and rewritten): Markdown outside code blocks and code spans (those are commands
    and settings, not links); in sources.yaml only the `docs:` lines (its `url:` lines are API bases that need
    not answer on their own; the live tests check those sources properly)."""
    if path == SOURCES:
        return [(m.start(), m.end()) for m in re.finditer(r"(?m)^\s*docs:.*$", text)]
    code = [(m.start(), m.end()) for rx in (CODE_BLOCK, CODE_SPAN) for m in rx.finditer(text)]
    regions, pos = [], 0
    for start, end in sorted(code):
        if start >= pos:
            regions.append((pos, start))
        pos = max(pos, end)
    return [*regions, (pos, len(text))]


def occurrences(path: Path, text: str):
    """(start, end, url) for every checkable link in the file, with trailing prose punctuation left out.
    Collecting and rewriting both use this, so a rewrite touches exactly the links that were checked: never
    part of a longer URL (an archive link wrapping another), never inside code."""
    for lo, hi in _checked_regions(path, text):
        for m in URL.finditer(text, lo, hi):
            url = m.group().rstrip(TRAILING)
            host = urlsplit(url).hostname or ""
            if "{" in url or "$" in url or host in SKIP_HOSTS or host.endswith(".example"):
                continue
            yield m.start(), m.start() + len(url), url


def collect_links() -> dict[str, set[Path]]:
    found: dict[str, set[Path]] = {}
    for path in [*DOCS, SOURCES]:
        for _, _, url in occurrences(path, path.read_text(encoding="utf-8")):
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
        registered = r.status_code == 200 and r.json().get("responseCode") == 1
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        return "unsure", type(exc).__name__
    if registered:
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
        hops: list[int] = []  # the status of each redirect followed
        current = url
        for _ in range(10):
            r = await _status(client, "HEAD", current)
            if r.status_code in UNSURE | {404, 501} or r.status_code >= 500:
                r = await _status(client, "GET", current)  # some servers answer HEAD badly
            if r.is_redirect:
                hops.append(r.status_code)
                current = str(r.next_request.url) if r.next_request else r.headers.get("location", "")
                continue
            break
        else:
            return "broken", "too many redirects"
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return "unsure", type(exc).__name__
    code = r.status_code
    if code in (404, 410):
        return "broken", f"HTTP {code}" + (f" (after redirect to {current})" if current != url else "")
    if code in UNSURE or code >= 500:
        return "unsure", f"HTTP {code}"
    if code >= 400:
        return "broken", f"HTTP {code}"
    if (
        hops
        and all(h in (301, 308) for h in hops)  # moved for good at every hop, not to a temporary page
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


async def check_pins() -> tuple[list[tuple[str, Path, str, str, str]], list[str]]:
    """([(label, file, pinned, latest, text to write) for each pin that is behind], [pins that could not be
    checked, and why])."""
    headers = {"User-Agent": AGENT, "Accept": "application/vnd.github+json"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    behind, problems = [], []
    async with httpx.AsyncClient(timeout=25, headers=headers) as client:
        for label, path, pattern, repo, prefix in PINS:
            m = re.search(pattern, path.read_text(encoding="utf-8"))
            if not m:
                problems.append(f"{label}: the pin is no longer found in {path.relative_to(ROOT)}")
                continue
            try:
                latest = await latest_release(client, repo)
            except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
                problems.append(f"{label}: GitHub did not answer ({type(exc).__name__})")
                continue
            if latest and _key(latest) > _key(m.group(1)):
                behind.append((label, path, m.group(1), latest, prefix + latest.lstrip("v")))
    return behind, problems


def apply_fixes(links: dict[str, set[Path]], moved: list[tuple[str, str]], pins: list) -> list[str]:
    changed = []
    new_for = dict(moved)
    for path in sorted({p for old in new_for for p in links[old]}):
        text = path.read_text(encoding="utf-8")
        hits = [(s, e, u) for s, e, u in occurrences(path, text) if u in new_for]
        for s, e, u in reversed(hits):  # from the end, so earlier offsets stay valid
            text = text[:s] + new_for[u] + text[e:]
        if hits:
            path.write_bytes(text.encode("utf-8"))
            changed += [f"{path.relative_to(ROOT)}: {u} -> {new_for[u]}" for u in dict.fromkeys(u for *_, u in hits)]
    for label, path, pinned, _latest, write in pins:
        _, _, pattern, *_ = next(p for p in PINS if p[0] == label)
        text = path.read_text(encoding="utf-8")
        m = re.search(pattern, text)
        text = text[: m.start(1)] + write + text[m.end(1) :]
        path.write_bytes(text.encode("utf-8"))
        changed.append(f"{path.relative_to(ROOT)}: {label} {pinned} -> {write}")
    return changed


def report(results, pins, pin_problems, changed, fixed: bool) -> str:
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
    if pin_problems:
        lines += ["", "### Pinned versions that could not be checked", ""] + [f"- {p}" for p in pin_problems]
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
    results, (pins, pin_problems) = await asyncio.gather(check_links(links), check_pins())
    changed = apply_fixes(links, results["moved"], pins) if args.fix else []
    text = report(results, pins, pin_problems, changed, args.fix)
    sys.stdout.write(text)
    if args.report:
        Path(args.report).write_bytes(text.encode("utf-8"))  # noqa: ASYNC240
    return 1 if results["broken"] or results["moved"] or pins or pin_problems else 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception:  # exit 2: the check itself failed, as opposed to 1: it found something
        import traceback

        traceback.print_exc()
        sys.exit(2)
