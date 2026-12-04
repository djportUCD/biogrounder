"""scripts/check_upstream.py: which links it checks, how it classifies redirects, and what --fix rewrites."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import httpx
import respx

_spec = importlib.util.spec_from_file_location(
    "check_upstream", Path(__file__).resolve().parents[1] / "scripts" / "check_upstream.py"
)
cu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cu)

OLD = "https://old.site.org/guide"
NEW = "https://new.site.org/docs/guide"


def _files(tmp_path, monkeypatch):
    md = tmp_path / "README.md"
    md.write_text(
        f"See {OLD}. Also [the guide]({OLD}) and _{OLD}_.\n"
        f"Archived: https://web.archive.org/web/2020/{OLD} and {OLD}/deeper\n"
        f"Run `curl {OLD}` or:\n```\nwget {OLD}\n```\n"
        "A DOI with brackets: https://doi.org/10.1016/S0140-6736(20)30183-5.\n",
        encoding="utf-8",
    )
    yaml = tmp_path / "sources.yaml"
    yaml.write_text(f"  - id: x\n    url: {OLD}\n    docs: {OLD}\n", encoding="utf-8")
    monkeypatch.setattr(cu, "ROOT", tmp_path)
    monkeypatch.setattr(cu, "DOCS", [md])
    monkeypatch.setattr(cu, "SOURCES", yaml)
    return md, yaml


def test_links_are_collected_whole_and_only_where_checked(tmp_path, monkeypatch):
    md, yaml = _files(tmp_path, monkeypatch)
    links = cu.collect_links()
    assert links[OLD] == {md, yaml}
    assert "https://doi.org/10.1016/S0140-6736(20)30183-5" in links  # balanced brackets stay in
    assert f"https://web.archive.org/web/2020/{OLD}" in links and f"{OLD}/deeper" in links


def test_fix_rewrites_exactly_the_checked_occurrences(tmp_path, monkeypatch):
    md, yaml = _files(tmp_path, monkeypatch)
    cu.apply_fixes(cu.collect_links(), [(OLD, NEW)], [])
    text = md.read_text(encoding="utf-8")
    assert f"See {NEW}. Also [the guide]({NEW}) and _{NEW}_." in text  # trailing punctuation kept
    assert f"https://web.archive.org/web/2020/{OLD}" in text and f"{OLD}/deeper" in text  # longer URLs untouched
    assert f"`curl {OLD}`" in text and f"wget {OLD}" in text  # code untouched
    assert yaml.read_text(encoding="utf-8") == f"  - id: x\n    url: {OLD}\n    docs: {NEW}\n"


def test_a_pin_bump_writes_only_the_version(tmp_path, monkeypatch):
    f = tmp_path / "Containerfile"
    f.write_text("COPY --from=ghcr.io/astral-sh/uv:0.13.12 /uv /bin/uv\n", encoding="utf-8")
    monkeypatch.setattr(cu, "ROOT", tmp_path)
    monkeypatch.setattr(cu, "PINS", [("uv", f, r"ghcr\.io/astral-sh/uv:([\d.]+)", "astral-sh/uv", "")])
    cu.apply_fixes({}, [], [("uv", f, "0.13.12", "0.14.0", "0.14.0")])
    assert f.read_text(encoding="utf-8") == "COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /bin/uv\n"


@respx.mock
def test_only_a_chain_of_permanent_redirects_counts_as_moved():
    respx.head("https://a.org/p").mock(return_value=httpx.Response(301, headers={"location": "https://b.org/p"}))
    respx.head("https://b.org/p").mock(return_value=httpx.Response(200))
    respx.head("https://c.org/p").mock(return_value=httpx.Response(301, headers={"location": "https://c.org/p2"}))
    respx.head("https://c.org/p2").mock(return_value=httpx.Response(302, headers={"location": "https://c.org/login"}))
    respx.head("https://c.org/login").mock(return_value=httpx.Response(200))
    respx.head("https://d.org/gone").mock(return_value=httpx.Response(301, headers={"location": "https://d.org/"}))
    respx.head("https://d.org/").mock(return_value=httpx.Response(200))
    respx.head("https://e.org/docs/").mock(
        return_value=httpx.Response(301, headers={"location": "https://e.org/docs/index.html"})
    )
    respx.head("https://e.org/docs/index.html").mock(return_value=httpx.Response(200))

    async def go():
        async with httpx.AsyncClient() as client:
            return [
                await cu.check_link(client, u)
                for u in ("https://a.org/p", "https://c.org/p", "https://d.org/gone", "https://e.org/docs/")
            ]

    moved, temporary, home, index = asyncio.run(go())
    assert moved == ("moved", "https://b.org/p")
    assert temporary == ("ok", "")  # ends on a temporary redirect: leave the link alone
    assert home[0] == "broken"  # the page is gone; the site sends you to its home page
    assert index == ("ok", "")
