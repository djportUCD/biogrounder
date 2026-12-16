"""Runtime settings. Everything is set by environment variables; nothing here is biology."""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
# Repo checkout: <repo>/src/biogrounder -> <repo>/knowledge
REPO_KNOWLEDGE = PACKAGE_DIR.parent.parent / "knowledge"
# Wheel install: knowledge/ is shipped as biogrounder/_seed_knowledge
SEED_KNOWLEDGE = PACKAGE_DIR / "_seed_knowledge"
USER_KNOWLEDGE = Path.home() / ".biogrounder" / "knowledge"
SHIPPED = ".shipped"  # inside a seeded knowledge folder: the files as the package first shipped them


# config.yaml last: a folder without it is seeded (again) at the next start, so a seed that stopped is finished
SEEDED = ("dictionary.yaml", "guidelines.yaml", "examples", "sources.yaml", "config.yaml")


def _put(src: Path, dst: Path) -> None:
    """Copy a file whole or not at all: another process reading the folder never sees half of it."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".tmp-{os.getpid()}-{dst.name}"
    try:
        shutil.copy2(src, tmp)
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


def _seed_file(src: Path, dest: Path, rel: Path) -> None:
    """One release file into the folder, unless the folder has its own. The copy as shipped is written only for
    a file the folder takes, and first: .shipped then says what the folder really started from (a guideline
    file of its own is not the release's), and a seed that stops between the two is done again."""
    if (dest / rel).exists():
        return
    _put(src, dest / SHIPPED / rel)
    _put(src, dest / rel)


def seed_folder(dest: Path) -> None:
    """Give a new knowledge folder the release's files, as the home folder gets them on first use: dictionary,
    guidelines, examples, sources and settings, and a copy of each as shipped (so it follows the new sources
    and settings of later releases). A file the folder already has is kept."""
    source = SEED_KNOWLEDGE if SEED_KNOWLEDGE.is_dir() else REPO_KNOWLEDGE
    dest = Path(dest)
    if not source.is_dir() or source.resolve() == dest.resolve():
        return
    for name in SEEDED:
        if (source / name).is_dir():
            for f in sorted((source / name).rglob("*")):
                if f.is_file():
                    _seed_file(f, dest, f.relative_to(source))
        elif (source / name).is_file():
            _seed_file(source / name, dest, Path(name))


def _needs_seed(path: Path) -> bool:
    """A new or empty folder, or one whose seed stopped before its settings were written."""
    if (path / "config.yaml").exists():
        return False
    return not (path / "sources.yaml").exists() or (path / SHIPPED).is_dir()


def resolve_knowledge_dir() -> Path:
    """Where examples, guidelines, the learning dictionary and runs live.

    Order: $BIOGROUNDER_KNOWLEDGE_DIR, ./knowledge, the repo's knowledge/ folder, then
    ~/.biogrounder/knowledge (seeded from the copy shipped in the package on first use, and given what a
    newer release adds; see seeding.py).
    """
    env = os.environ.get("BIOGROUNDER_KNOWLEDGE_DIR")
    if env:
        path = Path(env).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        if _needs_seed(path):  # a new folder: without the release's files it would have no sources at all
            try:
                seed_folder(path)
            except OSError as exc:  # a folder that cannot be written to still starts; the next start tries again
                logging.getLogger(__name__).warning("could not give %s the release's knowledge files: %s", path, exc)
        return path
    cwd = Path.cwd() / "knowledge"
    if (cwd / "config.yaml").exists():
        return cwd.resolve()
    if (REPO_KNOWLEDGE / "config.yaml").exists():
        return REPO_KNOWLEDGE
    if not (USER_KNOWLEDGE / "config.yaml").exists() and SEED_KNOWLEDGE.exists():
        shutil.copytree(SEED_KNOWLEDGE, USER_KNOWLEDGE, dirs_exist_ok=True)
        # What was shipped, as it was: so a later release that changes these files is not mistaken for the
        # person's own improvements (share_improvements compares with both).
        shutil.copytree(SEED_KNOWLEDGE, USER_KNOWLEDGE / SHIPPED, dirs_exist_ok=True)
    USER_KNOWLEDGE.mkdir(parents=True, exist_ok=True)
    from .seeding import keep_current

    keep_current(USER_KNOWLEDGE)  # once per release: the guidelines and examples a newer release added
    return USER_KNOWLEDGE


def _brain_mode() -> str:
    explicit = os.environ.get("BIOGROUNDER_BRAIN", "").strip().lower()
    if explicit:  # client, or a provider id from brain.PROVIDERS (checked when the brain is built)
        return explicit
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return "anthropic"
    return "client"


@dataclass
class Settings:
    knowledge_dir: Path = field(default_factory=resolve_knowledge_dir)
    # "client": the calling AI app (Claude Desktop, Claude Code, ChatGPT, ... on its own subscription)
    #           does the reasoning; the server supplies grounding, examples and validation.
    # Or a provider the server calls itself: anthropic, openai, gemini, mistral, groq, deepseek, xai,
    # openrouter, together, ollama, lmstudio, llamacpp, vllm, openai-compatible (see brain.PROVIDERS).
    brain: str = field(default_factory=_brain_mode)
    # The model at that provider. Default: claude-opus-5-5 for anthropic; a local server's loaded model.
    model: str = field(default_factory=lambda: os.environ.get("BIOGROUNDER_MODEL", ""))
    # Base URL of an OpenAI-compatible server, when not the provider's usual one (e.g. another port or host).
    llm_url: str | None = field(default_factory=lambda: os.environ.get("BIOGROUNDER_LLM_URL") or None)
    max_tokens: int | None = field(
        default_factory=lambda: int(v) if (v := os.environ.get("BIOGROUNDER_MAX_TOKENS", "").strip()) else None
    )
    # OpenAI-compatible servers only: seconds to wait for the model's answer to one request (default 300;
    # 0: no limit). Read when the brain is made, so a wrong value is reported there and not at start-up.
    llm_timeout: str = field(default_factory=lambda: os.environ.get("BIOGROUNDER_LLM_TIMEOUT", "").strip())
    # OpenAI-compatible servers only: a JSON object of further request fields, sent with every request, for
    # what differs by server and model family, e.g. {"reasoning_effort": "low", "cache_salt": "..."}.
    llm_extra_body: str = field(default_factory=lambda: os.environ.get("BIOGROUNDER_LLM_EXTRA_BODY", "").strip())
    effort: str = field(default_factory=lambda: os.environ.get("BIOGROUNDER_EFFORT", "high"))  # Claude only
    # Claude only: "default" lets the API re-run a declined request on a fallback model; "off" disables it.
    fallbacks: str = field(default_factory=lambda: os.environ.get("BIOGROUNDER_FALLBACKS", "default"))
    ols_base: str = field(default_factory=lambda: os.environ.get("BIOGROUNDER_OLS_URL", "https://www.ebi.ac.uk/ols4"))
    mygene_base: str = field(default_factory=lambda: os.environ.get("BIOGROUNDER_MYGENE_URL", "https://mygene.info/v3"))
    # Keep a record of each analysis beside its run: runs/records/<run_id>.jsonl (see record.py).
    record: bool = field(
        default_factory=lambda: os.environ.get("BIOGROUNDER_RECORD", "").strip().lower() in ("1", "true", "yes", "on")
    )
    http_timeout: float = field(default_factory=lambda: float(os.environ.get("BIOGROUNDER_HTTP_TIMEOUT", "30")))
    # Comma list of route groups to expose: "analyze", "refine".
    routes: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            r.strip() for r in os.environ.get("BIOGROUNDER_ROUTES", "analyze,refine").split(",") if r.strip()
        )
    )
    # If set, REST refine endpoints require header `Authorization: Bearer <token>`.
    admin_token: str | None = field(default_factory=lambda: os.environ.get("BIOGROUNDER_ADMIN_TOKEN") or None)
    # Host headers the HTTP MCP endpoint answers (DNS-rebinding protection). Add your own host name
    # when you serve it beyond this computer, e.g. "ontology.example.org,ontology.example.org:*".
    allowed_hosts: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            h.strip()
            for h in os.environ.get(
                "BIOGROUNDER_ALLOWED_HOSTS", "localhost,localhost:*,127.0.0.1,127.0.0.1:*,[::1],[::1]:*"
            ).split(",")
            if h.strip()
        )
    )
