"""What a knowledge folder gets from a newer release.

A knowledge folder is its owner's: examples, guidelines, settings and sources are theirs to edit, and a
release never overwrites what they changed or puts back what they removed. But a release also adds things
(a new source, a new guideline, a new setting), and those have to reach a folder that already exists.

The rule, for every kind of item: compare the folder with the files it started from.
- an item the release adds, which the folder never had: it arrives;
- an item the folder still has exactly as it started: it follows the release;
- an item the owner changed or removed: it stays as the owner left it.

"The files it started from" are in `.shipped/` inside the folder, written when the folder is seeded. Release
0.2.0 wrote no such copy, so what it shipped is recorded here (seed_0_2_0.json) and used for a folder without
one.

How each kind arrives:
- sources and settings are followed when the files are read, and nothing is written;
- guidelines and worked examples are written into the folder once per release, because they are things to
  read and edit there; `.shipped/received.json` records which, so one that is later removed stays removed.

Which folders follow releases: the one in the home directory and a new or empty folder named by
BIOGROUNDER_KNOWLEDGE_DIR (both seeded from the package, see config.seed_folder), and any other folder once
`biogrounder update-knowledge` has been run in it. A folder made by hand, or a checkout's knowledge/, is
otherwise left exactly as it is.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import time
from functools import cache
from pathlib import Path

from . import config

RECEIVED = "received.json"  # in .shipped/: what later releases have already added to this folder


def _yaml(path: Path) -> dict:
    from .knowledge import _load_yaml

    data = _load_yaml(path.read_text(encoding="utf-8")) if path.exists() else None
    return data if isinstance(data, dict) else {}


def _ids(items) -> list[str]:
    """The ids of a list of entries; anything that is not an entry with an id is passed over."""
    return [s["id"] for s in items or [] if isinstance(s, dict) and s.get("id")]


@contextlib.contextmanager
def _only_one(root: Path):
    """One process at a time writes to a folder (two MCP clients can start the server at the same moment).
    Yields False when another process holds the folder, so the caller leaves the work to it. A lock left by
    a process that died is taken over after a minute."""
    lock = root / config.SHIPPED / "updating.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            with contextlib.suppress(OSError):
                if time.time() - lock.stat().st_mtime > 60:
                    lock.unlink()
                    continue
            yield False
            return
    else:
        yield False
        return
    try:
        yield True
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()


@cache
def _first_release() -> dict:
    return json.loads((config.PACKAGE_DIR / "seed_0_2_0.json").read_text(encoding="utf-8"))


def release_folder(root: Path) -> Path | None:
    """The installed release's knowledge files; None when `root` is that very folder or there is none."""
    root = Path(root).resolve()
    for base in (config.SEED_KNOWLEDGE, config.REPO_KNOWLEDGE):
        if base.is_dir():
            return None if base.resolve() == root else base
    return None


def follows(root: Path) -> bool:
    """Does this folder take new sources and settings from the installed release?"""
    root = Path(root)
    return (root / config.SHIPPED).is_dir() or root.resolve() == config.USER_KNOWLEDGE.resolve()


def received(root: Path) -> dict:
    """The record of what this folder has been brought: the release, and guideline and example ids. A record
    that is missing, cannot be read or has another shape counts as empty, and is written anew."""
    path = Path(root) / config.SHIPPED / RECEIVED
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except OSError, ValueError:
        data = {}
    if not isinstance(data, dict):
        return {}
    out: dict = {"release": data["release"]} if isinstance(data.get("release"), str) else {}
    for name in ("guidelines", "examples"):
        if isinstance(data.get(name), list):
            out[name] = [i for i in data[name] if isinstance(i, str)]
    return out


def started_from(root: Path) -> dict:
    """What this folder started from: source, guideline and example ids, and the settings."""
    seeded = Path(root) / config.SHIPPED
    if (seeded / "config.yaml").exists():
        base = {
            "release": "",
            "sources": _ids(_yaml(seeded / "sources.yaml").get("sources")),
            "guidelines": _ids(_yaml(seeded / "guidelines.yaml").get("guidelines")),
            "examples": [p.stem for p in (seeded / "examples").glob("*.yaml")],
            "config": _yaml(seeded / "config.yaml"),
        }
    else:
        base = _first_release()
    got = received(root)
    return {
        "release": base["release"],  # set when there was no record and a release's files stand in for it
        "sources": set(base["sources"]),
        "guidelines": set(base["guidelines"]) | set(got.get("guidelines") or []),
        "examples": set(base["examples"]) | set(got.get("examples") or []),
        "config": base["config"],
    }


def _by_system(patterns) -> dict:
    return {p.get("system"): p for p in patterns or [] if isinstance(p, dict) and p.get("system")}


def follow_config(mine: dict, release: dict, started: dict) -> tuple[dict, list[str]]:
    """The settings to use, and which of them were taken from the release.

    `mine` is the folder's config.yaml as written. A setting it does not have and never had arrives; one it
    has unchanged since the folder was made follows the release; anything else is the owner's. The same rule
    is applied one level down, to the entries of a mapping (code_systems, kind_ontologies) and to
    identifier_patterns by system, so a new code system reaches a folder whose owner edited another one."""
    out, taken = dict(mine), []
    for key, new in release.items():
        if key not in mine:
            if key not in started:
                out[key] = new
                taken.append(key)
            continue
        cur = mine[key]
        if cur == new:
            continue
        if key in started and cur == started[key]:
            out[key] = new
            taken.append(key)
        elif isinstance(cur, dict) and isinstance(new, dict):
            old = started.get(key) if isinstance(started.get(key), dict) else {}
            merged = dict(cur)
            for sub, value in new.items():
                added = sub not in cur and sub not in old
                untouched = sub in cur and sub in old and cur[sub] == old[sub] and cur[sub] != value
                if added or untouched:
                    merged[sub] = value
                    taken.append(f"{key}.{sub}")
            out[key] = merged
        elif key == "identifier_patterns" and isinstance(cur, list) and isinstance(new, list):
            old, have = _by_system(started.get(key)), _by_system(cur)
            merged = list(cur)
            for system, pattern in _by_system(new).items():
                if system not in have and system not in old:
                    merged.append(pattern)
                    taken.append(f"{key}.{system}")
                elif system in have and old.get(system) == have[system] != pattern:
                    merged[merged.index(have[system])] = pattern
                    taken.append(f"{key}.{system}")
            out[key] = merged
    return out, taken


def settings_for(root: Path, mine: dict) -> dict:
    """config.yaml as the folder has it, with what a following folder takes from the installed release."""
    release = release_folder(root) if follows(root) else None
    if release is None or not (release / "config.yaml").exists():
        return mine
    return follow_config(mine, _yaml(release / "config.yaml"), started_from(root)["config"])[0]


def bring_up_to_date(root: Path, dry_run: bool = False) -> dict:
    """Add the guidelines and worked examples the installed release has and this folder never had, and from
    then on let the folder follow the release's new sources and settings. Returns what it did."""
    root = Path(root)
    if release_folder(root) is None:
        return {"folder": str(root), "note": "This folder is the release's own knowledge: there is nothing to add."}
    if dry_run:
        return _bring(root, dry_run=True)
    with _only_one(root) as mine:
        if not mine:
            return {"folder": str(root), "note": "Another process is bringing this folder up to date; left to it."}
        return _bring(root, dry_run=False)


def _bring(root: Path, dry_run: bool) -> dict:
    from . import __version__
    from .knowledge import KnowledgeStore
    from .textsim import normalize

    release = release_folder(root)
    assert release is not None
    started, got = started_from(root), received(root)
    mine, theirs = KnowledgeStore(root), KnowledgeStore(release)
    rules = mine.list_guidelines()
    have_ids, have_texts = {g.id for g in rules}, {normalize(g.text) for g in rules}
    new_rules = [
        g
        for g in theirs.list_guidelines()
        if g.id not in have_ids and g.id not in started["guidelines"] and normalize(g.text) not in have_texts
    ]
    have_examples = {e.id for e in mine.list_examples()}
    new_examples = [
        e.id for e in theirs.list_examples() if e.id not in have_examples and e.id not in started["examples"]
    ]
    have_sources = set(_ids(_yaml(root / "sources.yaml").get("sources")))
    new_sources = [
        s
        for s in _ids(_yaml(release / "sources.yaml").get("sources"))
        if s not in have_sources and s not in started["sources"]
    ]
    settings = follow_config(_yaml(root / "config.yaml"), _yaml(release / "config.yaml"), started["config"])[1]
    if not dry_run:
        if new_rules:
            mine.append_guidelines(new_rules)
        for example_id in new_examples:
            (root / "examples").mkdir(parents=True, exist_ok=True)
            shutil.copyfile(release / "examples" / f"{example_id}.yaml", root / "examples" / f"{example_id}.yaml")
        # Everything the release has beyond what the folder started from is recorded, also what was here
        # already (an earlier bring that stopped halfway, or the owner's own copy): removed later, it stays
        # removed.
        record = {
            "release": __version__,
            "guidelines": sorted(
                {
                    *(got.get("guidelines") or []),
                    *(g.id for g in theirs.list_guidelines() if g.id not in started["guidelines"]),
                }
            ),
            "examples": sorted(
                {
                    *(got.get("examples") or []),
                    *(e.id for e in theirs.list_examples() if e.id not in started["examples"]),
                }
            ),
        }
        path = root / config.SHIPPED / RECEIVED
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    note = (
        "Guidelines and examples are written into the folder; new sources and settings are read from the "
        "release each time. A setting you have not changed follows the release: give it your own value in "
        "config.yaml to keep it. To turn a new source off, give it `enabled: false` in sources.yaml."
    )
    if started["release"]:
        note += (
            f" This folder had no record of what it started from, so it was compared with release "
            f"{started['release']}: anything a later release added is treated as new, also if you had removed "
            "it. Remove it again and it stays removed."
        )
    return {
        "folder": str(root),
        "release": __version__,
        "compared_with": f"release {started['release']}"
        if started["release"]
        else "the files this folder started from",
        "dry_run": dry_run,
        "guidelines_added": [g.id for g in new_rules],
        "examples_added": new_examples,
        "sources_followed": new_sources,
        "settings_followed": settings,
        "note": note,
    }


def keep_current(root: Path) -> None:
    """Once per release, for the folder the package seeded: bring it up to date. A folder that cannot be
    written, or whose files cannot be read as they are, is used as it is: starting must not fail on this."""
    from . import __version__

    with contextlib.suppress(Exception):
        if received(root).get("release") == __version__ or release_folder(root) is None:
            return
        bring_up_to_date(root)
