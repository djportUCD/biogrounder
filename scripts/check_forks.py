"""Public forks with changes that are not in this repository. Run weekly by .github/workflows/upstream.yml.

    python scripts/check_forks.py                   # report only; exits 1 if a fork has new changes
    python scripts/check_forks.py --report f.md     # also write the report as Markdown

People improve a fork and forget to send the change back. This lists every public fork whose default branch
has commits this repository's main branch does not, with those commits and the files they touch, so a
maintainer can invite the author to open a pull request. The report ends with a marker of the forks' latest
commits, so the workflow posts again only when something new appears.

Commit messages are fork authors' text: they are shown inside code spans and @ signs are defused, so the
report never notifies anyone by itself. Inviting an author is a maintainer's decision.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import httpx

REPO = os.environ.get("GITHUB_REPOSITORY", "djportUCD/biogrounder")
API = "https://api.github.com"
AGENT = "fork-check/1.0 (python-httpx)"
MAX_FORKS = 300


def _safe(text: str, limit: int = 100) -> str:
    """One line of untrusted text, safe to show in an issue: a code span with no way out, no mentions."""
    line = (text or "").splitlines()[0] if text else ""
    # No backticks (cannot leave the code span), no live @mentions, no HTML comments (cannot fake the marker).
    line = line.replace("`", "'").replace("@", "@\u200b").replace("<", "\u2039").replace(">", "\u203a")
    return "`" + (line[: limit - 1] + "…" if len(line) > limit else line) + "`"


async def _get(client: httpx.AsyncClient, url: str, **params) -> httpx.Response:
    r = await client.get(url, params=params or None)
    r.raise_for_status()
    return r


async def forks_with_changes(client: httpx.AsyncClient) -> tuple[str, list[dict]]:
    base = (await _get(client, f"{API}/repos/{REPO}")).json()["default_branch"]
    forks, page = [], 1
    while len(forks) < MAX_FORKS:
        batch = (await _get(client, f"{API}/repos/{REPO}/forks", per_page=100, page=page, sort="newest")).json()
        forks += batch
        if len(batch) < 100:
            break
        page += 1
    found = []
    for f in forks[:MAX_FORKS]:
        owner, branch = f["owner"]["login"], f["default_branch"]
        try:
            cmp = (await _get(client, f"{API}/repos/{REPO}/compare/{base}...{owner}:{branch}")).json()
        except httpx.HTTPStatusError:
            continue  # deleted, private now, or its branch is gone
        if cmp.get("ahead_by", 0) <= 0:
            continue
        commits = cmp.get("commits") or []
        found.append(
            {
                "fork": f["full_name"],
                "owner": owner,
                "url": f["html_url"],
                "branch": branch,
                "ahead": cmp["ahead_by"],
                "behind": cmp.get("behind_by", 0),
                "head": commits[-1]["sha"][:12] if commits else "",
                "compare": f"https://github.com/{REPO}/compare/{base}...{owner}:{branch}",
                "commits": [
                    (c["sha"][:7], c["commit"]["message"], (c["commit"].get("author") or {}).get("date", "")[:10])
                    for c in commits[-10:]
                ],
                "files": sorted({x["filename"] for x in cmp.get("files") or []}),
            }
        )
    return base, found


def report(base: str, found: list[dict]) -> str:
    lines = ["## Forks with changes not in " + base, ""]
    if not found:
        return "\n".join([*lines, "No public fork has changes that are not here."]) + "\n"
    lines += [
        f"{len(found)} public fork(s) have commits that `{base}` does not. Look at what they changed; if it is "
        "useful, invite the author to open a pull request (a suggested message is at the end).",
        "",
    ]
    for f in found:
        lines += [
            f"### [{f['fork']}]({f['url']}) ({f['ahead']} commit(s) ahead, {f['behind']} behind)",
            "",
            f"[Compare with {base}]({f['compare']}) · owner: [{f['owner']}](https://github.com/{f['owner']})",
            "",
        ]
        lines += [f"- {sha} {date} {_safe(msg)}" for sha, msg, date in f["commits"]]
        if f["files"]:
            shown = ", ".join(_safe(x, 80) for x in f["files"][:15])
            lines += ["", f"Files: {shown}" + (f" and {len(f['files']) - 15} more" if len(f["files"]) > 15 else "")]
        lines.append("")
    lines += [
        "<details><summary>A message to invite an author</summary>",
        "",
        "> Hi! Your fork of BioGrounder has changes that look useful to everyone who uses it. Would you open a "
        "pull request so they can be reviewed and merged? CONTRIBUTING.md explains how (it takes a few minutes), "
        "and the licence asks that shared modified versions be offered back (section 3e). Thank you!",
        "",
        "</details>",
        "",
        "<!-- forks: " + ",".join(f"{f['fork']}@{f['head']}" for f in sorted(found, key=lambda x: x["fork"])) + " -->",
    ]
    return "\n".join(lines) + "\n"


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--report", help="also write the report to this Markdown file")
    args = ap.parse_args()
    headers = {"User-Agent": AGENT, "Accept": "application/vnd.github+json"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(timeout=30, headers=headers) as client:
        base, found = await forks_with_changes(client)
    text = report(base, found)
    sys.stdout.write(text)
    if args.report:
        Path(args.report).write_bytes(text.encode("utf-8"))  # noqa: ASYNC240
    return 1 if found else 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception:  # exit 2: the check itself failed, as opposed to 1: it found something
        import traceback

        traceback.print_exc()
        sys.exit(2)
