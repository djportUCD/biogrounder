"""Runtime settings. Everything is set by environment variables; nothing here is biology."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
# Repo checkout: <repo>/src/description_to_ontology_plus_mcp -> <repo>/knowledge
REPO_KNOWLEDGE = PACKAGE_DIR.parent.parent / "knowledge"
# Wheel install: knowledge/ is shipped as description_to_ontology_plus_mcp/_seed_knowledge
SEED_KNOWLEDGE = PACKAGE_DIR / "_seed_knowledge"
USER_KNOWLEDGE = Path.home() / ".description-to-ontology-plus-mcp" / "knowledge"


def resolve_knowledge_dir() -> Path:
    """Where examples, guidelines, the learning dictionary and runs live.

    Order: $DESCRIPTION_TO_ONTOLOGY_KNOWLEDGE_DIR, ./knowledge, the repo's knowledge/ folder, then
    ~/.description-to-ontology-plus-mcp/knowledge (seeded from the copy shipped in the package on first use).
    """
    env = os.environ.get("DESCRIPTION_TO_ONTOLOGY_KNOWLEDGE_DIR")
    if env:
        path = Path(env).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path
    cwd = Path.cwd() / "knowledge"
    if (cwd / "config.yaml").exists():
        return cwd.resolve()
    if (REPO_KNOWLEDGE / "config.yaml").exists():
        return REPO_KNOWLEDGE
    if not (USER_KNOWLEDGE / "config.yaml").exists() and SEED_KNOWLEDGE.exists():
        shutil.copytree(SEED_KNOWLEDGE, USER_KNOWLEDGE, dirs_exist_ok=True)
    USER_KNOWLEDGE.mkdir(parents=True, exist_ok=True)
    return USER_KNOWLEDGE


def _brain_mode() -> str:
    explicit = os.environ.get("DESCRIPTION_TO_ONTOLOGY_BRAIN", "").strip().lower()
    if explicit in {"anthropic", "client"}:
        return explicit
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return "anthropic"
    return "client"


@dataclass
class Settings:
    knowledge_dir: Path = field(default_factory=resolve_knowledge_dir)
    # "anthropic": the server reasons with Claude (needs credentials).
    # "client": the calling AI (Claude Desktop, Claude Code, ...) does the reasoning;
    #           the server supplies grounding, examples and validation.
    brain: str = field(default_factory=_brain_mode)
    model: str = field(default_factory=lambda: os.environ.get("DESCRIPTION_TO_ONTOLOGY_MODEL", "claude-opus-5-5"))
    effort: str = field(default_factory=lambda: os.environ.get("DESCRIPTION_TO_ONTOLOGY_EFFORT", "high"))
    # "default" lets the API re-run a declined request on a fallback model; "off" disables it.
    fallbacks: str = field(default_factory=lambda: os.environ.get("DESCRIPTION_TO_ONTOLOGY_FALLBACKS", "default"))
    ols_base: str = field(default_factory=lambda: os.environ.get("DESCRIPTION_TO_ONTOLOGY_OLS_URL", "https://www.ebi.ac.uk/ols4"))
    mygene_base: str = field(default_factory=lambda: os.environ.get("DESCRIPTION_TO_ONTOLOGY_MYGENE_URL", "https://mygene.info/v3"))
    http_timeout: float = field(default_factory=lambda: float(os.environ.get("DESCRIPTION_TO_ONTOLOGY_HTTP_TIMEOUT", "30")))
    # Comma list of route groups to expose: "analyze", "refine".
    routes: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            r.strip() for r in os.environ.get("DESCRIPTION_TO_ONTOLOGY_ROUTES", "analyze,refine").split(",") if r.strip()
        )
    )
    # If set, REST refine endpoints require header `Authorization: Bearer <token>`.
    admin_token: str | None = field(default_factory=lambda: os.environ.get("DESCRIPTION_TO_ONTOLOGY_ADMIN_TOKEN") or None)
