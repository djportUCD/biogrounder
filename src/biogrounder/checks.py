"""Checks anyone (or any AI) can run and read, and change proposals that go to people for review.

- validate_knowledge: are the knowledge files well formed, and does every ID in them exist, stay
  current and carry the label written next to it? CI runs this on every pull request.
- list_tests / read_test / run_tests: the project's own test suite, readable and runnable, so an AI
  can see how the system is checked and diagnose a failure.
- propose_change: writes a proposal file and returns a pre-filled GitHub issue link. Nothing is sent
  and nothing in the code or knowledge changes: a person reads the proposal, submits it, and the
  maintainers review it like any other contribution. The server holds no GitHub credentials, so
  text it reads (which may contain injected instructions) can never push, merge or open anything.
"""

from __future__ import annotations

import ast
import asyncio
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlencode

from pydantic import BaseModel, Field, ValidationError

from .config import PACKAGE_DIR
from .knowledge import _dump_yaml, _load_yaml, now, slugify
from .models import DictionaryEntry, Example, Guideline
from .validation import norm

if TYPE_CHECKING:
    from .pipeline import Engine

REPO_ROOT = PACKAGE_DIR.parent.parent
TESTS_DIR = REPO_ROOT / "tests"
DEFAULT_REPOSITORY = "djportUCD/biogrounder"


# ================================================================ knowledge files
def _unknown_keys(data: dict, model: type[BaseModel], where: str) -> list[str]:
    """Keys a model doesn't know are usually typos ('forbiden'), and would be silently ignored."""
    out = [f"{where}: unknown field '{k}'" for k in data if k not in model.model_fields]
    for field, sub in (("annotations", "ExpectedAnnotation"), ("forbidden", "ForbiddenAnnotation")):
        inner = model.model_fields.get(field)
        if inner is None or not isinstance(data.get(field), list):
            continue
        from . import models

        sub_model = getattr(models, sub)
        for i, row in enumerate(data[field]):
            if isinstance(row, dict):
                out += [f"{where}: {field}[{i}]: unknown field '{k}'" for k in row if k not in sub_model.model_fields]
    return out


def _load_mapping(path: Path, errors: list[str]) -> dict:
    """A knowledge file's top-level mapping; a parse error or wrong shape is recorded, and {} returned."""
    try:
        data = _load_yaml(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        errors.append(f"{path.name}: not valid YAML: {exc}".splitlines()[0])
        return {}
    if not isinstance(data, dict):
        errors.append(f"{path.name}: expected a mapping at the top level")
        return {}
    return data


def check_files(root: Path) -> dict[str, Any]:
    """Offline checks of the knowledge folder: every file parses, fields are known, IDs are well formed."""
    errors: list[str] = []
    warnings: list[str] = []
    curie = re.compile(r"^[A-Za-z][A-Za-z0-9_.]*:\S+$")
    ids: dict[str, set[str]] = {}  # CURIE -> labels written next to it

    def note(c: str | None, label: str | None, where: str) -> None:
        if not c:
            return
        if not curie.match(c):
            errors.append(f"{where}: '{c}' is not a CURIE (PREFIX:ID)")
            return
        ids.setdefault(c, set())
        if label:
            ids[c].add(label)

    examples_dir = root / "examples"
    for p in sorted(examples_dir.glob("*.yaml")) if examples_dir.exists() else []:
        where = f"examples/{p.name}"
        try:
            data = _load_yaml(p.read_text(encoding="utf-8")) or {}
            data.setdefault("id", p.stem)
            ex = Example.model_validate(data)
        except Exception as exc:  # bad YAML or a bad shape: report it and go on
            errors.append(f"{where}: {exc}".splitlines()[0])
            continue
        errors += _unknown_keys(data, Example, where)
        if ex.id != p.stem:
            errors.append(f"{where}: id '{ex.id}' does not match the file name")
        expected = set()
        for a in ex.annotations:
            note(a.curie, a.label, where)
            expected |= {a.curie, *a.acceptable}
            for alt in a.acceptable:
                note(alt, None, where)
            if a.mention and norm(a.mention) not in norm(ex.text):
                warnings.append(f"{where}: mention '{a.mention}' is not in the text (fine if the concept is implied)")
        for f in ex.forbidden:
            if not f.curie and not f.mention:
                errors.append(f"{where}: a forbidden entry needs a curie or a mention")
            note(f.curie, None, where)
            if f.curie and f.curie in expected:
                errors.append(f"{where}: {f.curie} is both expected and forbidden")
            if not f.reason:
                warnings.append(f"{where}: forbidden {f.curie or f.mention} has no reason; the model learns from it")

    dict_path = root / "dictionary.yaml"
    if dict_path.exists():
        data = _load_mapping(dict_path, errors)
        seen: set[tuple[str, str]] = set()
        for i, row in enumerate(data.get("entries") or []):
            where = f"dictionary.yaml entries[{i}]"
            try:
                e = DictionaryEntry.model_validate(row)
            except ValidationError as exc:
                errors.append(f"{where}: {exc}".splitlines()[0])
                continue
            key = (norm(e.phrase), e.curie)
            if key in seen:
                errors.append(f"{where}: duplicate entry '{e.phrase}' -> {e.curie}")
            seen.add(key)
            if e.status != "rejected":
                note(e.curie, e.label, where)

    guide_path = root / "guidelines.yaml"
    if guide_path.exists():
        data = _load_mapping(guide_path, errors)
        gids = set()
        for i, row in enumerate(data.get("guidelines") or []):
            try:
                g = Guideline.model_validate(row)
            except ValidationError as exc:
                errors.append(f"guidelines.yaml [{i}]: {exc}".splitlines()[0])
                continue
            if g.id in gids:
                errors.append(f"guidelines.yaml: duplicate id '{g.id}'")
            gids.add(g.id)

    cfg_path = root / "config.yaml"
    if cfg_path.exists():
        from typing import get_args

        from .models import EntityKind

        cfg = _load_mapping(cfg_path, errors)
        kinds = set(get_args(EntityKind))
        for k in cfg.get("kind_ontologies") or {}:
            if k not in kinds:
                errors.append(f"config.yaml kind_ontologies: '{k}' is not a known kind ({', '.join(sorted(kinds))})")

    return {"errors": errors, "warnings": warnings, "ids": ids}


async def validate_knowledge(engine: Engine, live: bool = True) -> dict[str, Any]:
    """check_files, plus (live) every ID resolved: it must exist, should be current, and should carry the label
    written next to it (OntoGPT's VALID / LABEL_DIFFERS / obsolete checks)."""
    res = check_files(engine.store.root)
    ids: dict[str, set[str]] = res.pop("ids")
    errors, warnings = res["errors"], res["warnings"]
    checked = 0
    if live and ids:
        sem = asyncio.Semaphore(6)

        async def one(c: str, labels: set[str]) -> None:
            nonlocal checked
            async with sem:
                try:
                    term = await (engine.genes.get(c) if c.startswith("NCBIGene:") else engine.sources.resolve(c))
                except Exception as exc:
                    warnings.append(f"{c}: could not be checked ({type(exc).__name__}); try again later")
                    return
            checked += 1
            if term is None:
                errors.append(f"{c}: does not exist in its ontology")
                return
            if getattr(term, "obsolete", False):
                rb = getattr(term, "replaced_by", None)
                errors.append(f"{c}: is obsolete" + (f" (replaced by {rb})" if rb else ""))
            known = {norm(term.label), *(norm(s) for s in term.synonyms)}
            if c.startswith("NCBIGene:"):
                symbol, _, name = term.label.partition(":")
                known |= {norm(symbol.split("(")[0]), norm(name)}
            for label in labels:
                if norm(label) not in known and norm(label) != norm(term.label):
                    warnings.append(f"{c}: written as '{label}', but its label is '{term.label}' (LABEL_DIFFERS)")

        await asyncio.gather(*(one(c, labels) for c, labels in sorted(ids.items())))
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "ids": len(ids),
        "ids_checked_live": checked if live else 0,
        "knowledge_dir": str(engine.store.root),
    }


def json_schemas() -> dict[str, dict]:
    """JSON Schemas for the knowledge files, so editors can check them as you type (see CONTRIBUTING.md)."""

    class DictionaryFile(BaseModel):
        entries: list[DictionaryEntry] = Field(default_factory=list)

    class GuidelinesFile(BaseModel):
        guidelines: list[Guideline] = Field(default_factory=list)

    out = {}
    for name, model in (
        ("example", Example),
        ("dictionary", DictionaryFile),
        ("guidelines", GuidelinesFile),
        ("proposal", Proposal),
    ):
        schema = model.model_json_schema()
        schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
        schema["title"] = {
            "example": "Worked example (knowledge/examples/*.yaml)",
            "dictionary": "Learning dictionary (knowledge/dictionary.yaml)",
            "guidelines": "Curation guidelines (knowledge/guidelines.yaml)",
            "proposal": "Change proposal (knowledge/proposals/*.yaml)",
        }[name]
        out[name] = schema
    return out


def write_schemas(folder: Path) -> list[Path]:
    import json

    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, schema in json_schemas().items():
        path = folder / f"{name}.schema.json"
        path.write_bytes((json.dumps(schema, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        paths.append(path)
    return paths


# ================================================================ the test suite
def _tests_available() -> bool:
    return TESTS_DIR.is_dir() and (TESTS_DIR / "conftest.py").exists()


def list_tests(repository: str = DEFAULT_REPOSITORY) -> dict[str, Any]:
    """Every test file with its purpose and test names, read from the source (no code is run)."""
    if not _tests_available():
        return {
            "available": False,
            "where": f"https://github.com/{repository}/tree/main/tests",
            "note": "This install has no tests folder; read them on GitHub.",
        }
    files = []
    for p in sorted(TESTS_DIR.glob("test_*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        tests = [
            {"name": n.name, "about": (ast.get_docstring(n) or "").split("\n")[0]}
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")
        ]
        files.append(
            {"file": p.name, "about": (ast.get_docstring(tree) or "").strip(), "tests": tests, "live": "live" in p.stem}
        )
    return {
        "available": True,
        "files": files,
        "how": "Offline tests answer from recorded outside services (tests/conftest.py), so they are fast and "
        "repeatable. Live tests (test_live.py) ask the real services. Worked examples in knowledge/examples "
        "are scored with evaluate (server-side model) or get_test_cases + score_answer (any AI).",
        "online": f"https://github.com/{repository}/tree/main/tests",
    }


def read_test(name: str) -> dict[str, Any]:
    """The source of one test file, or of one test function in it ('test_core.py::test_name')."""
    if not _tests_available():
        return {"available": False}
    file, _, func = name.partition("::")
    file = Path(file).name
    if not file.endswith(".py"):
        file += ".py"
    path = TESTS_DIR / file
    if not (path.exists() and (file.startswith("test_") or file == "conftest.py")):
        raise KeyError(f"no test file named {file}; see list_tests")
    src = path.read_text(encoding="utf-8")
    if func:
        node = next((n for n in ast.parse(src).body if getattr(n, "name", None) == func), None)
        if node is None:
            raise KeyError(f"{file} has no {func}")
        src = ast.get_source_segment(src, node) or ""
    return {"file": file, "function": func or None, "source": src}


def run_tests(selection: list[str] | None = None, live: bool = False, timeout: float = 600) -> dict[str, Any]:
    """Run the project's own tests with pytest. Only names from list_tests are accepted, so this runs the
    project's code and nothing else."""
    if not _tests_available():
        return {"available": False, "note": "Tests run from a source checkout (git clone the repository)."}
    targets = []
    known = {p.name for p in TESTS_DIR.glob("test_*.py")}
    for s in selection or []:
        file, _, func = s.partition("::")
        file = Path(file).name if file.endswith(".py") else Path(file).name + ".py"
        if file not in known or (func and not re.fullmatch(r"test_\w+", func)):
            raise KeyError(f"unknown test '{s}'; see list_tests")
        targets.append(str(TESTS_DIR / file) + (f"::{func}" if func else ""))
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-rfE",
        "--no-header",
        "-p",
        "no:cacheprovider",
        *(targets or [str(TESTS_DIR)]),
    ]
    if not live:
        cmd += ["-m", "not live"]
    try:
        done = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"passed": False, "summary": f"stopped after {timeout:.0f} s"}
    out = (done.stdout + done.stderr).strip()
    summary = out.splitlines()[-1] if out else ""
    return {"passed": done.returncode == 0, "summary": summary, "output": out[-6000:]}


# ================================================================ proposals
ProposalKind = Literal["example", "dictionary", "guideline", "source", "test", "code", "other"]
LABELS = {
    "example": "gold-example",
    "dictionary": "dictionary",
    "guideline": "guideline",
    "source": "source",
    "test": "test",
    "code": "code-change",
    "other": "proposal",
}


class Proposal(BaseModel):
    """A suggested change, written for a person to review. Never applied automatically."""

    kind: ProposalKind
    title: str = Field(description="One line, e.g. 'Ground mouse obesity to MP:0001261, not HP:0001513'.")
    problem: str = Field(description="What went wrong or is missing, with the text or run that shows it.")
    diagnosis: str = Field(
        default="", description="Why it happened, as far as you can tell (which step, which rule, which test)."
    )
    change: str = Field(
        default="",
        description="The proposed change: YAML for knowledge files, a unified diff or plain "
        "description for code. Keep it short and exact.",
    )
    evidence: list[str] = Field(
        default_factory=list, description="Run IDs, test names, IDs, PMIDs or links that support it."
    )
    created: str = Field(default="", description="Set by the server when the proposal is saved.")
    by: str = Field(default="", description="Who or what drafted it (e.g. the AI app and model). Optional.")


def _check_change(kind: str, change: str) -> list[str]:
    """For knowledge proposals, check the YAML parses into the right shape before a person sees it."""
    if kind not in ("example", "dictionary", "guideline") or not change.strip():
        return []
    try:
        data = _load_yaml(change)
    except Exception as exc:
        return [f"the change is not valid YAML: {exc}".splitlines()[0]]
    try:
        if kind == "example":
            Example.model_validate(data)
        elif kind == "dictionary":
            for row in data if isinstance(data, list) else (data.get("entries") or [data]):
                DictionaryEntry.model_validate(row)
        else:
            for row in data if isinstance(data, list) else (data.get("guidelines") or [data]):
                Guideline.model_validate(row)
    except (ValidationError, AttributeError, TypeError) as exc:
        return [f"the change does not fit the {kind} format: {exc}".splitlines()[0]]
    return []


def propose_change(root: Path, proposal: Proposal, repository: str = DEFAULT_REPOSITORY) -> dict[str, Any]:
    """Save the proposal under knowledge/proposals/ and build the GitHub link a person can open to submit it."""
    proposal.created = now()  # set here, never taken from the caller: it becomes part of the file name
    problems = _check_change(proposal.kind, proposal.change)
    folder = root / "proposals"
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{proposal.created[:10]}-{slugify(proposal.title)[:60]}"
    path, n = folder / f"{stem}.yaml", 2
    while path.exists():
        path, n = folder / f"{stem}-{n}.yaml", n + 1
    if not path.resolve().is_relative_to(folder.resolve()):
        raise ValueError("the proposal title does not make a safe file name")
    path.write_bytes(_dump_yaml(proposal.model_dump()).encode("utf-8"))

    # Fill the fields of the "proposal" issue form (.github/ISSUE_TEMPLATE/proposal.yml) by their ids.
    drafted = (
        "Drafted with the MCP server's propose_change tool"
        + (f" by {proposal.by}" if proposal.by else "")
        + ". Please review before acting on it."
    )
    fields = {
        "problem": proposal.problem,
        "diagnosis": proposal.diagnosis,
        "change": proposal.change,
        "evidence": "\n".join(f"- {e}" for e in proposal.evidence) + f"\n\n{drafted}",
    }
    budget = 5000  # very long issue URLs are refused; the saved file always holds everything
    for key in ("change", "diagnosis", "problem"):
        over = sum(len(v) for v in fields.values()) - budget
        if over > 0 and len(fields[key]) > 200:
            keep = max(200, len(fields[key]) - over - 120)
            fields[key] = fields[key][:keep] + f"\n…(cut: the full text is in {path.name}; attach that file)"
    params = {
        "template": "proposal.yml",
        "title": f"[{proposal.kind}] {proposal.title}",
        "labels": LABELS[proposal.kind],
        **{k: v for k, v in fields.items() if v.strip()},
    }
    url = f"https://github.com/{repository}/issues/new?" + urlencode(params)
    return {
        "saved": str(path),
        "format_problems": problems,
        "submit_url": url,
        "next": "Nothing has been sent. Show the person the proposal and the link; they open it, read it, and "
        "submit the issue themselves if they agree. Maintainers review it like any other contribution."
        + (" Fix the format problems first." if problems else ""),
    }


def list_proposals(root: Path) -> list[dict[str, Any]]:
    folder = root / "proposals"
    out = []
    for p in sorted(folder.glob("*.yaml")) if folder.exists() else []:
        problem: list[str] = []
        data = _load_mapping(p, problem)
        if problem:  # edited by hand, perhaps: said, and the others are still listed
            out.append({"file": p.name, "error": problem[0]})
            continue
        out.append(
            {"file": p.name, "kind": data.get("kind"), "title": data.get("title"), "created": data.get("created")}
        )
    return out


# ------------------------------------------------------------------ sharing what was improved locally
LEDGER = ".shared.json"  # in proposals/: fingerprints of what share_improvements already drafted


def shared_baseline(root: Path) -> Path | None:
    """The shared knowledge to compare a knowledge folder with: the copy shipped in the installed package, or
    the repository's knowledge/ when a checkout runs with a separate folder. None when `root` is the
    repository's own knowledge/: there, git already shows what changed."""
    from .config import REPO_KNOWLEDGE, SEED_KNOWLEDGE

    root = Path(root).resolve()
    if (REPO_KNOWLEDGE / "config.yaml").exists() and root == REPO_KNOWLEDGE.resolve():
        return None
    for base in (SEED_KNOWLEDGE, REPO_KNOWLEDGE):
        if (base / "config.yaml").exists() and base.resolve() != root:
            return base
    return None


def _fingerprint(kind: str, item: Any) -> str:
    """What identifies a dictionary entry, example or guideline when remembering what was drafted."""
    import hashlib
    import json

    from .textsim import normalize

    if kind == "dictionary":
        return f"{normalize(item.phrase)}|{item.curie}|{item.status}"
    if kind == "examples":
        body = json.dumps(item.model_dump(), sort_keys=True, default=str).encode()
        return f"{item.id}|{hashlib.sha256(body).hexdigest()[:16]}"
    return normalize(item.text)


def _ledger(root: Path) -> dict[str, set[str]]:
    import json

    p = root / "proposals" / LEDGER
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except ValueError:
        data = {}
    return {k: set(data.get(k) or []) for k in ("dictionary", "examples", "guidelines")}


def _remember(root: Path, found: dict[str, list]) -> None:
    import json

    seen = _ledger(root)
    for k, v in found.items():
        seen[k] |= {_fingerprint(k, x) for x in v}
    p = root / "proposals" / LEDGER
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(json.dumps({k: sorted(v) for k, v in seen.items()}, indent=1).encode("utf-8"))


def local_improvements(root: Path, baseline: Path, include_drafted: bool = False) -> dict[str, list]:
    """What this knowledge folder has that the shared knowledge does not: dictionary entries a person
    confirmed or rejected (and learned ones seen at least twice), new or changed worked examples, and new
    guidelines. Compared with the current shared copy AND with the files as they were first installed
    (`.shipped`), so a newer release changing a shipped file is not mistaken for a local improvement. Items
    already drafted by share_improvements are left out unless include_drafted."""
    from .config import SHIPPED
    from .knowledge import KnowledgeStore, holds_elsewhere
    from .textsim import normalize

    mine = KnowledgeStore(root)
    shared = [KnowledgeStore(baseline)]
    if (Path(root) / SHIPPED / "config.yaml").exists():
        shared.append(KnowledgeStore(Path(root) / SHIPPED))
    known = {(normalize(e.phrase), e.curie, e.status) for s in shared for e in s.list_dictionary()}
    entries = [
        e
        for e in mine.list_dictionary()
        if (normalize(e.phrase), e.curie, e.status) not in known
        and (e.status != "learned" or (e.count >= 2 and holds_elsewhere(e)))
    ]
    theirs = [{ex.id: ex.model_dump() for ex in s.list_examples()} for s in shared]
    examples = [ex for ex in mine.list_examples() if all(t.get(ex.id) != ex.model_dump() for t in theirs)]
    rules = {normalize(g.text) for s in shared for g in s.list_guidelines()}
    guidelines = [g for g in mine.list_guidelines() if normalize(g.text) not in rules]
    found = {"dictionary": entries, "examples": examples, "guidelines": guidelines}
    if include_drafted:
        return found
    drafted = _ledger(Path(root))
    return {k: [x for x in v if _fingerprint(k, x) not in drafted[k]] for k, v in found.items()}


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def share_hint(root: Path) -> str | None:
    """One line saying how many local improvements could be shared, or None. Never raises: a hint must not
    turn a tool's successful answer into an error (an unreadable file is reported by validate_knowledge)."""
    try:
        baseline = shared_baseline(root)
        if baseline is None:
            return None
        n = sum(len(v) for v in local_improvements(root, baseline).values())
    except Exception:
        return None
    if not n:
        return None
    return (
        f"{_plural(n, 'improvement', 'improvements')} on this machine {'is' if n == 1 else 'are'} not in the shared "
        "project yet. share_improvements drafts them as one suggestion for the maintainers to review "
        "(nothing is sent unless the person submits it)."
    )


def share_improvements(
    root: Path, repository: str = DEFAULT_REPOSITORY, by: str = "", version: str = "", again: bool = False
) -> dict[str, Any]:
    """Draft one proposal from everything improved locally and not yet shared (or drafted), saved like
    propose_change. again=True drafts it all again, including what was drafted before."""
    baseline = shared_baseline(root)
    if baseline is None:
        return {
            "counts": {},
            "note": "This is the repository's own knowledge folder, so your changes are already in git: commit "
            "them on a branch and open a pull request (`git diff knowledge/` shows them).",
        }
    try:
        found = local_improvements(root, baseline, include_drafted=again)
    except Exception as exc:  # a knowledge file that does not parse: say which, do not draft half of it
        return {"error": f"could not read the knowledge files ({exc}); run validate_knowledge to find the problem"}
    counts = {k: len(v) for k, v in found.items()}
    if not any(counts.values()):
        drafted = any(_ledger(Path(root)).values())
        return {
            "counts": counts,
            "note": "Nothing new to share."
            + (
                " Earlier drafts are in proposals/ (list_proposals); submit them, or call again with again=True "
                "to draft everything again."
                if drafted
                else ""
            ),
        }

    entries = [e.model_dump(exclude={"updated"}) for e in found["dictionary"]]
    rules = [g.model_dump() for g in found["guidelines"]]
    examples = [ex.model_dump() for ex in found["examples"]]
    present = [k for k, n in counts.items() if n]
    if present == ["dictionary"]:
        kind, change = "dictionary", {"entries": entries}
    elif present == ["guidelines"]:
        kind, change = "guideline", {"guidelines": rules}
    elif present == ["examples"] and len(examples) == 1:
        kind, change = "example", examples[0]
    else:
        kind = "other"
        change = {
            **({"dictionary": {"entries": entries}} if entries else {}),
            **({"guidelines": {"guidelines": rules}} if rules else {}),
            **({"examples": examples} if examples else {}),
        }
    parts = [
        _plural(counts["dictionary"], "dictionary entry", "dictionary entries") if entries else "",
        _plural(counts["examples"], "worked example", "worked examples") if examples else "",
        _plural(counts["guidelines"], "guideline", "guidelines") if rules else "",
    ]
    proposal = Proposal(
        kind=kind,
        title="Improvements from using BioGrounder: " + ", ".join(p for p in parts if p),
        problem="These were added or confirmed while using BioGrounder"
        + (f" {version}" if version else "")
        + " and are not in the shared knowledge files yet.",
        diagnosis="Dictionary entries: confirmed = a person said this phrase means this ID; rejected = a person "
        "said it does not; learned = picked up from use and seen `count` times (only those seen at least twice "
        "are included).",
        change=_dump_yaml(change),
        evidence=[f"compared with the knowledge shipped with biogrounder {version}"] if version else [],
        by=by,
    )
    out = propose_change(root, proposal, repository)
    _remember(Path(root), found)
    out["counts"] = counts
    out["review_first"] = (
        "Read it with the person before they submit it: the phrases and notes come from work on this machine."
        + (
            " Worked examples include their full text: submit them only if that text may be published."
            if examples
            else ""
        )
    )
    return out
