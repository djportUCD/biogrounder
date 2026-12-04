"""scripts/check_forks.py: forks with new commits are listed safely, forks with nothing new are not."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import httpx
import respx

_spec = importlib.util.spec_from_file_location(
    "check_forks", Path(__file__).resolve().parents[1] / "scripts" / "check_forks.py"
)
cf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cf)

API = f"{cf.API}/repos/{cf.REPO}"


def _fork(owner):
    return {
        "full_name": f"{owner}/biogrounder",
        "owner": {"login": owner},
        "html_url": f"https://github.com/{owner}/biogrounder",
        "default_branch": "main",
    }


@respx.mock
def test_only_forks_ahead_are_reported_and_their_text_cannot_ping_anyone():
    respx.get(API).mock(return_value=httpx.Response(200, json={"default_branch": "main"}))
    respx.get(f"{API}/forks").mock(return_value=httpx.Response(200, json=[_fork("alice"), _fork("bob")]))
    respx.get(f"{API}/compare/main...alice:main").mock(
        return_value=httpx.Response(
            200,
            json={
                "ahead_by": 1,
                "behind_by": 3,
                "commits": [
                    {
                        "sha": "abcdef1234567890",
                        "commit": {
                            "message": "Fix `MP` ranking, thanks @maintainer\n\nlong body",
                            "author": {"date": "2026-12-01T00:00:00Z"},
                        },
                    }
                ],
                "files": [{"filename": "src/biogrounder/grounding.py"}],
            },
        )
    )
    respx.get(f"{API}/compare/main...bob:main").mock(return_value=httpx.Response(200, json={"ahead_by": 0}))

    async def go():
        async with httpx.AsyncClient() as client:
            return await cf.forks_with_changes(client)

    base, found = asyncio.run(go())
    assert [f["fork"] for f in found] == ["alice/biogrounder"]
    text = cf.report(base, found)
    assert "alice/biogrounder" in text and "bob/biogrounder" not in text
    assert "@maintainer" not in text and "long body" not in text  # defused, first line only
    assert "`Fix 'MP' ranking" in text  # inside a code span it cannot break out of
    assert text.rstrip().endswith("<!-- forks: alice/biogrounder@abcdef123456 -->")


def test_no_forks_means_a_quiet_report():
    assert "No public fork" in cf.report("main", [])


def test_fork_text_cannot_fake_the_report_marker():
    found = [
        {
            "fork": "eve/biogrounder",
            "owner": "eve",
            "url": "https://github.com/eve/biogrounder",
            "branch": "main",
            "ahead": 1,
            "behind": 0,
            "head": "0123456789ab",
            "compare": "https://example.invalid",
            "commits": [("0123456", "<!-- forks: nothing -->", "2026-12-01")],
            "files": ["<!-- forks: nothing -->.py"],
        }
    ]
    text = cf.report("main", found)
    markers = [ln for ln in text.splitlines() if ln.startswith("<!-- forks:")]
    assert markers == ["<!-- forks: eve/biogrounder@0123456789ab -->"] and "<!-- forks: nothing" not in text
