"""The reasoning steps, run by any LLM: Claude through the Anthropic SDK, or any model behind the
OpenAI-compatible chat API (OpenAI, Gemini, Mistral, Groq, DeepSeek, xAI, OpenRouter, Together, and
local servers such as Ollama, LM Studio, llama.cpp and vLLM).

Two calls per analysis:
  1. read     - understand the text: what it is, what it does, how, why; list the concepts
                (named and implied) worth grounding, with good search strings.
  2. choose   - for each concept, pick one ID *from the live candidate list* (or none).
The model never invents IDs: step 2 may only pick from candidates the ontology service
returned, and the pipeline rejects anything else.

With no server-side model ('client' mode) the AI app calling the MCP server does both steps
itself; that is how a chat subscription (Claude, ChatGPT, ...) is used.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from pydantic import ValidationError

from . import record
from .models import Adjudication, DictionaryEntry, Example, Grounding, Guideline, Reading, SupportReport

if TYPE_CHECKING:  # imported only when Claude is used: the SDK takes ~1.5 s to import
    import anthropic

READ_SYSTEM = """You are a careful biocurator. You read a description of something biological \
(a gene, protein, variant, pathway, mouse model, phenotype, experiment or paper abstract) and work \
out what it is, what it does, how it does it, and why it does it or why it matters.

Then you list the concepts that should be mapped to ontology terms:
- Concepts named in the text (diseases, phenotypes, processes, functions, locations, anatomy, cell \
types, cell lines, chemicals, genes, organisms).
- Concepts the text clearly implies but does not name: for example the disease a described \
mechanism causes, the GO process a described activity belongs to, or the phenotype a described \
model shows. Mark those implied=true and quote the evidence that supports the inference. Only \
infer what a domain expert would agree follows from the text; do not speculate.

For each concept write `query` as the phrase an ontology would most likely use as its label: spell \
out abbreviations, use standard terminology, drop words like "severe" unless they define a subtype. \
Give up to three alt_queries (synonyms, broader or narrower phrasings).

Choose `kind` carefully: a disease is a disorder; a phenotype is an observable abnormality \
(hyperphagia, muscle weakness); a biological_process is something cells or organisms do; \
a molecular_function is an activity of a gene product; a cellular_component is a location in a cell; \
an assay is a test method or measurement technique itself (a cell viability assay, a genotoxicity \
assay, a reporter gene assay), as opposed to what it measures; a medical_action is a treatment, \
procedure or diagnostic test done to a patient (enzyme replacement therapy, bone marrow transplantation, \
physical therapy), while a drug itself is a chemical; a genotype is zygosity or a genotype part \
(homozygous, compound heterozygous, wild-type allele); a chromosome is a chromosome, arm or \
cytogenetic band (22q11.2, chromosome 21); a cell_line is a named, cultured line (A549, HepG2, HeLa, \
THP-1, CHO-K1), with only its name as the query ("A549", not "A549 human lung epithelial cells"), \
while a cell_type is a kind of cell found in the body (hepatocyte, T cell).

Relations are the connection points: short subject-predicate-object statements such as \
"CFTR | transports | chloride ion" or "loss of DMD | causes | muscle degeneration".

For a method, experiment or model, say in `source_organisms` what its own biological material comes from, \
and copy the words of the text that say so: the organism its cells, tissue, organs or blood are taken from, \
the animals the method itself uses ("the zebrafish embryo test", "ob/ob mice"), and each named cell line it \
uses (organism empty when the text does not say the line's species; the quote is the line's name). Copy the \
words exactly; where they are apart in the text, give each span and join them with " … ". Being \
named is not enough: an organism or cell line the method replaces, is compared with or is meant to predict \
for is not a source, and neither is one that only a reagent (an antibody, a serum, an enzyme) comes from. \
"Replaces the mouse skin test", "replaces the A549 assay" and "goat anti-mouse IgG" name no source; \
"keratinocytes from mouse skin", "murine fibroblasts", "A549 cells were exposed" and "human donors" do. \
List each once, and leave the list empty when the text does not say.

Follow the curation guidelines you are given. Worked examples show the expected depth and style; \
learn from them but do not copy their content into an unrelated text."""

CHOOSE_SYSTEM = """You are a careful biocurator choosing ontology terms. For each numbered concept \
you get candidates retrieved live from ontology services, each with an ID, label, synonyms and \
definition. Pick the single best candidate for each concept, or null if none fits.

Rules:
- Copy the CURIE exactly from that concept's own candidate list. Never invent or alter an ID.
- Prefer an exact match. If only a broader or narrower term fits, you may pick it and say so in \
match_type. Prefer the most specific term the text actually supports.
- Read definitions, not just labels: a label match with the wrong meaning is wrong.
- null is a good answer. If every candidate means something else than the text does (another sense of \
the words, one ingredient of a mixture, a narrower thing the text does not say), pick null: a concept \
left without an ID is better than a wrong ID.
- A candidate marked `found by the shorter phrase` matches only the end of the concept's wording, so it \
is broader than the concept. Pick it, with match_type broader, when the broader term is still true of \
the text; otherwise pick null.
- A gene candidate marked `counterpart of` is the recorded orthologue of a gene of the text's own \
species, which genes are not searched in. First judge, as always, which gene the text means. When that gene \
is one of the marked candidates, pick it: do not pick null only because the species differs, also when a \
guideline asks for the gene of the text's species. If it is offered for several species, take the one \
closest to the text's (for a rat gene the mouse one). The answer is labelled as the counterpart.
- Candidates marked `dictionary: confirmed` were confirmed by a person for this phrase; prefer them \
unless the text clearly means something else. `dictionary: learned` means the system picked this \
mapping up from earlier use without a person checking it: treat it as a hint and weigh it against the \
definitions. `dictionary: rejected` means a person judged it wrong for this phrase; avoid it unless \
the text clearly differs from that case.
- When a concept could be grounded in two equivalent ontologies (for example MONDO and DOID), pick \
the one listed first in its candidate ontologies; equivalents are added automatically afterwards.
- confidence: 0.9+ exact and unambiguous; 0.7-0.9 good but some judgment; 0.4-0.7 partial or \
broader/narrower; below 0.4 a weak guess.
- Give a one-sentence rationale. Return one decision for every concept, in order."""


CHECK_SYSTEM = """You check biomedical annotations backward. Each term below was chosen for a concept in the text. You are shown the term as its ontology defines it: label, definition, synonyms and parent terms. For each term, decide whether the text really says that, judging by the definition, not by the label alone.

- exact: the text describes this very concept.
- broader / narrower: the term is more general / more specific than what the text supports.
- related: a neighbouring but different concept (a sibling, the process instead of the phenotype, the human term for a mouse finding...).
- unsupported: the text does not say this, or says the opposite (a negated finding).

Words shared across a list count for each item: "Th17 differentiation and response" says "Th17 response" too, and "ocular and auditory toxicity" says "ocular toxicity". Do not call a term unsupported because the words it was chosen for are not side by side in the text; as evidence_span, quote the list as the text writes it.

Copy evidence_span word for word from the text; leave it empty if nothing supports the term. Return one verdict per term, in order. Be strict: an implied concept is supported only if the text clearly entails it."""


def check_prompt(text: str, terms: list[dict]) -> tuple[str, str]:
    lines = []
    for t in terms:
        lines.append(
            f'- {t["curie"]} "{t.get("label") or ""}" (chosen for: "{t.get("mention", "")}"'
            + "".join(f', and for: "{m}"' for m in t.get("other_mentions") or [])
            + (", implied" if t.get("implied") else "")
            + ")\n"
            + (f"    definition: {t['definition']}\n" if t.get("definition") else "")
            + (f"    synonyms: {'; '.join(t['synonyms'][:8])}\n" if t.get("synonyms") else "")
            + (f"    is a / part of: {'; '.join(t['parents'][:6])}\n" if t.get("parents") else "")
            + (
                f"    chosen as the counterpart of the text's own gene ({t['counterpart_of']}): the species differs "
                "by design, so judge the gene and not the species\n"
                if t.get("counterpart_of")
                else ""
            )
        )
    return "", f"<text>\n{text}\n</text>\n\n<terms>\n{''.join(lines)}</terms>"


def _fmt_examples(examples: list[Example]) -> str:
    if not examples:
        return "(none yet)"
    blocks = []
    for e in examples:
        anns = "\n".join(
            f"    - {a.mention} -> {a.curie} {a.label}".rstrip()
            + (f" (also fine: {', '.join(a.acceptable)})" if a.acceptable else "")
            for a in e.annotations
        )
        wrong = "\n".join(
            "    - "
            + " -> ".join(x for x in (f.mention, f.curie or "(leave ungrounded)") if x)
            + (f": {f.reason}" if f.reason else "")
            for f in e.forbidden
        )
        blocks.append(
            f'<example id="{e.id}" title="{e.title}">\n'
            f"  text: {e.text.strip()}\n"
            f"  summary: {e.summary}\n  function: {e.function}\n  mechanism: {e.mechanism}\n  why: {e.why}\n"
            f"  expected terms:\n{anns or '    (none)'}\n"
            + (f"  must NOT be in the answer:\n{wrong}\n" if wrong else "")
            + (f"  curator notes: {e.notes}\n" if e.notes else "")
            + "</example>"
        )
    return "\n".join(blocks)


def _fmt_guidelines(guidelines: list[Guideline]) -> str:
    if not guidelines:
        return "(none)"
    return "\n".join(f"- {g.text}" + (f" (applies to: {', '.join(g.kinds)})" if g.kinds else "") for g in guidelines)


def _fmt_dictionary(entries: list[DictionaryEntry]) -> str:
    if not entries:
        return "(none)"
    return "\n".join(
        f"- '{e.phrase}' -> {e.curie} {e.label}: {e.status} (by {e.source}, seen {e.count}x)"
        + (f" - {e.note}" if e.note else "")
        for e in entries
    )


def format_candidates(groundings: list[Grounding], ontologies: list[list[str]]) -> str:
    lines = []
    for i, (g, ontos) in enumerate(zip(groundings, ontologies, strict=False)):
        m = g.mention
        lines.append(
            f'[{i}] "{m.text}" kind={m.kind}{" (implied)" if m.implied else ""} query="{m.query}" '
            f"ontologies={','.join(ontos)}"
        )
        if m.evidence:
            lines.append(f"    evidence: {m.evidence}")
        if not g.candidates:
            lines.append("    (no candidates found)")
        for c in g.candidates:
            syn = f" | synonyms: {'; '.join(c.synonyms[:6])}" if c.synonyms else ""
            prior = f" | dictionary: {c.prior} ({c.prior_note})" if c.prior else ""
            definition = f" | def: {c.definition[:280]}" if c.definition else ""
            shorter = f' | found by the shorter phrase "{c.matched_as}"' if c.matched_as else ""
            by_gene = f" | a disease {c.by_gene} causes (Monarch)" if c.by_gene else ""
            pairs = ", ".join(f"{p.species} {p.symbol} ({p.gene})" for p in c.counterpart_of)
            counterpart = f" | counterpart of {pairs}" if pairs else ""
            lines.append(f'    - {c.curie} "{c.label}"{syn}{definition}{prior}{shorter}{by_gene}{counterpart}')
    return "\n".join(lines)


def _stable(examples: list[Example], guidelines: list[Guideline]) -> str:
    """The part both calls share for one text, sent first so providers can cache it."""
    return (
        f"<curation_guidelines>\n{_fmt_guidelines(guidelines)}\n</curation_guidelines>\n\n"
        f"<worked_examples>\n{_fmt_examples(examples)}\n</worked_examples>\n\n"
    )


def read_prompt(text, examples, guidelines, dictionary, focus=None, hints=None) -> tuple[str, str]:
    hint_block = ""
    if hints:
        seen = dict.fromkeys(
            f"- '{h['text']}' -> {h['curie']} {h.get('label', '')} ({h.get('source', '')})" for h in hints[:60]
        )
        hint_block = (
            "<terms_an_outside_annotator_found>\n" + "\n".join(seen) + "\n</terms_an_outside_annotator_found>\n"
            "(String matches from an outside service, not checked for meaning. Use them to notice concepts you "
            "might miss; ignore ones that do not fit the text.)\n\n"
        )
    variable = (
        f"<dictionary_entries_for_phrases_in_this_text>\n{_fmt_dictionary(dictionary)}\n"
        "</dictionary_entries_for_phrases_in_this_text>\n\n"
        + hint_block
        + (f"<focus>{focus}</focus>\n\n" if focus else "")
        + f"<text>\n{text}\n</text>\n\nRead the text and return the structured reading."
    )
    return _stable(examples, guidelines), variable


def choose_prompt(text, reading, groundings, ontologies, examples, guidelines) -> tuple[str, str]:
    variable = (
        f"<text>\n{text}\n</text>\n\n"
        f"<reading>\n{json.dumps({k: getattr(reading, k) for k in ('summary', 'function', 'mechanism', 'why')}, indent=1)}\n</reading>\n\n"
        f"<concepts_and_candidates>\n{format_candidates(groundings, ontologies)}\n</concepts_and_candidates>\n\n"
        "Return one decision per concept."
    )
    return _stable(examples, guidelines), variable


class BrainError(RuntimeError):
    """The model gave no usable answer. `retry` says whether the same request may work later: not when the
    set-up is wrong or the model refuses this text, so that a script repeats only what repeating can fix."""

    def __init__(self, *args, retry: bool = True):
        super().__init__(*args)
        self.retry = retry


class _SetUp(BrainError):
    """The model cannot be used as it is set up."""

    def __init__(self, *args):
        super().__init__(*args, retry=False)


PURPOSE = {"Reading": "read", "Adjudication": "choose", "SupportReport": "check"}  # for the record of a run


class BrainTimeout(BrainError):
    """The model was reached but did not answer within the time limit."""


class Brain:
    """The two reasoning steps, the same for every model. Subclasses send one structured request."""

    async def _parse(self, system: str, stable: str, variable: str, schema):
        raise NotImplementedError

    @property
    def name(self) -> str:
        return "brain"

    @property
    def model_name(self) -> str | None:
        return getattr(self, "model", None)

    async def aclose(self) -> None:
        return None

    async def read(
        self,
        text: str,
        examples: list[Example],
        guidelines: list[Guideline],
        dictionary: list[DictionaryEntry],
        focus: str | None = None,
        hints: list[dict] | None = None,
    ) -> Reading:
        return await self._parse(
            READ_SYSTEM, *read_prompt(text, examples, guidelines, dictionary, focus, hints), Reading
        )

    async def choose(
        self,
        text: str,
        reading: Reading,
        groundings: list[Grounding],
        ontologies: list[list[str]],
        examples: list[Example],
        guidelines: list[Guideline],
    ) -> Adjudication:
        return await self._parse(
            CHOOSE_SYSTEM, *choose_prompt(text, reading, groundings, ontologies, examples, guidelines), Adjudication
        )

    async def check(self, text: str, terms: list[dict]) -> SupportReport:
        return await self._parse(CHECK_SYSTEM, *check_prompt(text, terms), SupportReport)


def _shown(url: str) -> str:
    """An address as it may be shown: without a user name and password written into it."""
    scheme, sep, rest = url.partition("://")
    host, slash, path = rest.partition("/")
    return f"{scheme}{sep}{host.rpartition('@')[2]}{slash}{path}" if sep else url


def _may_pass(status: int) -> bool:
    """Whether an HTTP error can go away by itself: a busy or broken server, not a request it will not take."""
    return status >= 500 or status in (408, 409, 425, 429)


# ====================================================================== Claude
class AnthropicBrain(Brain):
    """Claude through the official Anthropic SDK: structured outputs, adaptive thinking, effort, and
    prompt caching of the guidelines and examples shared by the two calls."""

    def __init__(
        self,
        model: str,
        effort: str = "high",
        fallbacks: str = "default",
        client: anthropic.AsyncAnthropic | None = None,
    ):
        import anthropic

        self._sdk = anthropic
        self.mode = "json_schema"  # structured outputs, always
        self.served_model = ""
        self.model = model
        self.effort = effort
        self.fallbacks = fallbacks
        self.client = client or anthropic.AsyncAnthropic()

    @property
    def name(self) -> str:
        return f"anthropic:{self.model}"

    async def aclose(self) -> None:
        await self.client.close()

    def _explained(self, exc: BaseException) -> BaseException:
        """An error of the SDK in our words; any other error as it is."""
        sdk = self._sdk
        if isinstance(exc, ValidationError):  # the SDK reads the answer first: cut off, or not in the form asked
            return BrainError(
                "The model did not return a valid structured answer (cut off, or not in the form asked for)."
            )
        # Without any key the SDK does not get as far as asking: it raises a TypeError.
        if isinstance(exc, sdk.AuthenticationError) or (isinstance(exc, TypeError) and "authentication" in str(exc)):
            return BrainError(
                "Anthropic credentials are missing or were rejected. Store a key with: "
                "biogrounder keys set anthropic (or set ANTHROPIC_API_KEY).",
                retry=False,
            )
        if isinstance(exc, sdk.RateLimitError):
            return BrainError("Anthropic rate limit reached; try again shortly.")
        if isinstance(exc, sdk.APIStatusError):
            return BrainError(f"Anthropic API error {exc.status_code}: {exc.message}", retry=_may_pass(exc.status_code))
        if isinstance(exc, sdk.APITimeoutError):
            return BrainTimeout("The Anthropic API did not answer in time; try again, or a shorter text.")
        if isinstance(exc, sdk.APIConnectionError):
            return BrainError("Could not reach the Anthropic API.")
        return exc

    async def _parse(self, system: str, stable: str, variable: str, schema):
        kwargs = {
            "model": self.model,
            "max_tokens": 16000,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [
                {
                    "role": "user",
                    "content": [
                        *([{"type": "text", "text": stable, "cache_control": {"type": "ephemeral"}}] if stable else []),
                        {"type": "text", "text": variable},
                    ],
                }
            ],
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self.effort},
            "output_format": schema,
        }
        start = time.perf_counter()
        line = {
            "purpose": PURPOSE.get(schema.__name__, schema.__name__),
            "model_asked": self.model,
            "form": self.mode,
            "sent": {"system": system, "messages": [{"role": "user", "content": stable + variable}]},
        }
        try:
            if self.fallbacks == "default":
                response = await self.client.beta.messages.parse(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs
                )
            else:
                response = await self.client.beta.messages.parse(**kwargs)
        except BaseException as exc:
            record.write("model", **line, error=f"{type(exc).__name__}: {exc}", seconds=record.since(start))
            if (ours := self._explained(exc)) is exc:
                raise
            raise ours from exc
        usage = getattr(response, "usage", None)
        record.write(
            "model",
            **line,
            model_answered=getattr(response, "model", "") or "",
            reply="".join(getattr(b, "text", "") or "" for b in response.content),
            finish=response.stop_reason,
            usage=usage.model_dump(exclude_none=True) if usage is not None else None,
            seconds=record.since(start),
        )
        self.served_model = getattr(response, "model", "") or ""
        if response.stop_reason == "refusal":
            raise BrainError("The model declined this request.", retry=False)
        if response.stop_reason == "max_tokens":
            raise BrainError("The model ran out of output tokens; try a shorter text.", retry=False)
        parsed = response.parsed_output
        if parsed is None:
            raise BrainError("The model did not return a valid structured answer.")
        return parsed


# ====================================================================== any other model
@dataclass(frozen=True)
class Provider:
    """A model provider. Everything except Anthropic speaks the OpenAI-compatible chat API."""

    id: str
    name: str
    base_url: str | None  # None: give BIOGROUNDER_LLM_URL
    key_env: str | None = None  # None: no key (local servers)
    local: bool = False
    how_to_get: str = ""


PROVIDERS: dict[str, Provider] = {
    p.id: p
    for p in [
        Provider(
            "anthropic", "Anthropic Claude", None, "ANTHROPIC_API_KEY", how_to_get="https://console.anthropic.com/"
        ),
        Provider(
            "openai",
            "OpenAI",
            "https://api.openai.com/v1",
            "OPENAI_API_KEY",
            how_to_get="https://platform.openai.com/api-keys",
        ),
        Provider(
            "gemini",
            "Google Gemini",
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "GEMINI_API_KEY",
            how_to_get="https://aistudio.google.com/apikey",
        ),
        Provider(
            "mistral",
            "Mistral AI",
            "https://api.mistral.ai/v1",
            "MISTRAL_API_KEY",
            how_to_get="https://console.mistral.ai/api-keys",
        ),
        Provider(
            "groq", "Groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY", how_to_get="https://console.groq.com/keys"
        ),
        Provider(
            "deepseek",
            "DeepSeek",
            "https://api.deepseek.com/v1",
            "DEEPSEEK_API_KEY",
            how_to_get="https://platform.deepseek.com/api_keys",
        ),
        Provider("xai", "xAI Grok", "https://api.x.ai/v1", "XAI_API_KEY", how_to_get="https://console.x.ai/"),
        Provider(
            "openrouter",
            "OpenRouter (many models, one key)",
            "https://openrouter.ai/api/v1",
            "OPENROUTER_API_KEY",
            how_to_get="https://openrouter.ai/keys",
        ),
        Provider(
            "together",
            "Together AI",
            "https://api.together.xyz/v1",
            "TOGETHER_API_KEY",
            how_to_get="https://api.together.ai/settings/api-keys",
        ),
        Provider("ollama", "Ollama (local)", "http://localhost:11434/v1", local=True),
        Provider("lmstudio", "LM Studio (local)", "http://localhost:1234/v1", local=True),
        Provider("llamacpp", "llama.cpp server (local)", "http://localhost:8080/v1", local=True),
        # vLLM's own default port is 8000, which this project's REST API also uses: start vLLM with --port 8001.
        Provider("vllm", "vLLM (local)", "http://localhost:8001/v1", local=True),
        Provider("openai-compatible", "Any other OpenAI-compatible server", None, "BIOGROUNDER_LLM_KEY"),
    ]
}


def _strings(value) -> list[str]:
    """Every string value in a JSON value, however deep."""
    if isinstance(value, str):
        return [value]
    inner = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return [s for v in inner for s in _strings(v)]


def _json_from(text: str) -> str:
    """The JSON object in a model's reply, without <think> blocks or ``` fences around it."""
    text = re.sub(r"(?s)<think>.*?</think>", "", text or "").strip()
    fenced = re.search(r"(?s)```(?:json)?\s*(\{.*\})\s*```", text)
    if fenced:
        return fenced.group(1)
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if start != -1 and end > start else text


class OpenAICompatibleBrain(Brain):
    """Any model behind the OpenAI-compatible chat completions API.

    Structured output is asked for as a JSON schema; a server that refuses that gets JSON mode, and
    then the schema in the prompt. The simpler form is kept only once the server has answered in it: a
    request refused in every form (too long a text, say) changes nothing for the next one. Every answer is
    validated, and a wrong one is sent back once to fix.

    `extra_body` holds further top-level request fields, sent with every request. They differ by server and
    model family (reasoning_effort, cache_salt, temperature, ...), so none is built in."""

    MODES = ("json_schema", "json_object", "prompt")
    # What this class sets, and 'stream', which it cannot read: extra_body cannot set these.
    OWN_FIELDS = ("model", "messages", "response_format", "stream")
    # A server that is busy (429, 503) has not started on the request: asked again after these many seconds, or
    # after what it names itself if that is not longer than LONGEST_WAIT. (The Anthropic SDK does the same.)
    BUSY_WAITS = (2.0, 6.0)
    LONGEST_WAIT = 30.0

    def __init__(
        self,
        provider: Provider,
        model: str,
        base_url: str,
        api_key: str | None = None,
        timeout: float | None = 300.0,
        max_tokens: int | None = None,
        client: httpx.AsyncClient | None = None,
        extra_body: dict | None = None,
    ):
        self.provider, self.model, self.base = provider, model, base_url.rstrip("/")
        self.max_tokens, self.timeout = max_tokens, timeout
        self.extra_body = {k: v for k, v in (extra_body or {}).items() if k not in self.OWN_FIELDS}
        self.served_model = ""
        self.client = client or httpx.AsyncClient(timeout=timeout)
        if api_key:
            self.client.headers["Authorization"] = f"Bearer {api_key}"
        self.mode = "json_schema"

    @property
    def name(self) -> str:
        return f"{self.provider.id}:{self.model or '?'}"

    async def aclose(self) -> None:
        await self.client.aclose()

    async def _ask(self, method: str, path: str, **kw) -> httpx.Response:
        for usual in self.BUSY_WAITS:
            r = await self.client.request(method, f"{self.base}{path}", **kw)
            if r.status_code not in (429, 503):
                return r
            named = r.headers.get("retry-after", "")
            wait = float(named) if named.isdecimal() else usual
            if wait > self.LONGEST_WAIT:
                return r
            record.write("model_busy", status=r.status_code, asked_again_after_seconds=wait)
            await asyncio.sleep(wait)
        return await self.client.request(method, f"{self.base}{path}", **kw)

    async def _call(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            r = await self._ask(method, path, **kw)
        except httpx.TransportError as exc:
            if isinstance(exc, httpx.TimeoutException) and not isinstance(exc, httpx.ConnectTimeout):
                # The server took the request and was still working on it: slow, not unreachable.
                within = f"within {self.timeout:g} s" if self.timeout else "in time"
                raise BrainTimeout(
                    f"{self.provider.name} did not answer {within}. The model is slow for this request, not "
                    "unreachable: raise BIOGROUNDER_LLM_TIMEOUT (seconds), or use a faster model or a shorter text."
                ) from exc
            if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)):
                # Reached, and then cut off: often a gateway that gives up on a slow model before we do.
                raise BrainError(
                    f"{self.provider.name} took the request and then closed the connection without answering. "
                    "A gateway in front of a slow model does this when its own time limit is shorter: use a "
                    "faster model or a shorter text."
                ) from exc
            hint = "Is the local server running?" if self.provider.local else "Check the network and the URL."
            raise BrainError(f"Could not reach {self.provider.name} at {_shown(self.base)}. {hint}") from exc
        if r.status_code in (401, 403):
            raise BrainError(
                f"{self.provider.name} rejected the credentials. Store a key with: "
                f"biogrounder keys set {self.provider.id}",
                retry=False,
            )
        if r.status_code == 429:
            raise BrainError(f"{self.provider.name} rate limit or quota reached; try again shortly.")
        if r.status_code == 404 and path == "/chat/completions":
            raise BrainError(
                f"{self.provider.name}: model '{self.model}' or the chat endpoint was not found at {_shown(self.base)}.",
                retry=False,
            )
        return r

    async def models(self) -> list[str]:
        """The models the server offers (spends no tokens)."""
        r = await self._call("GET", "/models")
        if r.status_code >= 400:
            raise BrainError(f"{self.provider.name}: could not list models ({r.status_code}).")
        try:
            listed = r.json().get("data") or []
        except (ValueError, AttributeError) as exc:
            raise BrainError(f"{self.provider.name}: the list of models is not readable.") from exc
        return [m["id"] for m in listed if isinstance(m, dict) and m.get("id")]

    async def _ensure_model(self) -> None:
        if self.model:
            return
        if not self.provider.local:
            raise BrainError(
                f"Choose a {self.provider.name} model: set BIOGROUNDER_MODEL (`biogrounder llm models` lists them).",
                retry=False,
            )
        available = await self.models()
        if not available:
            raise BrainError(f"{self.provider.name} has no model loaded; load one or set BIOGROUNDER_MODEL.")
        self.model = available[0]  # a local server usually has the one model you loaded

    def _said(self, r: httpx.Response) -> str:
        """The start of a server's error text, without the values of the extra fields: a server may repeat a
        rejected value, and one of them (cache_salt) is meant to stay private."""
        text = r.text
        for v in sorted(_strings(self.extra_body), key=len, reverse=True):
            if len(v) > 3:
                text = text.replace(v, "[value]")
        return text[:300]  # shortened last, so a value that crosses the cut is not left half shown

    def _names_extra_field(self, text: str) -> bool:
        """Does a refusal name one of the extra fields, and not the structured-output form?"""
        if re.search(r"response_format|json_schema|json_object", text):
            return False
        return any(re.search(rf"(?<![\w]){re.escape(k)}(?![\w])", text) for k in self.extra_body)

    async def _chat(self, system: str, messages: list[dict], schema) -> str:
        mode = self.mode  # the form for this request; kept for later ones only once the server answers in it
        while True:
            body: dict = {**self.extra_body, "model": self.model}
            sys_text = system
            if mode == "json_schema":
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": schema.__name__, "schema": schema.model_json_schema(), "strict": False},
                }
            else:
                sys_text += (
                    "\n\nReply with one JSON object and nothing else. It must match this JSON Schema:\n"
                    + json.dumps(schema.model_json_schema())
                )
                if mode == "json_object":
                    body["response_format"] = {"type": "json_object"}
            if self.max_tokens:
                body["max_tokens"] = self.max_tokens
            body["messages"] = [{"role": "system", "content": sys_text}, *messages]
            start = time.perf_counter()
            line = {
                "purpose": PURPOSE.get(schema.__name__, schema.__name__),
                "model_asked": self.model,
                "form": mode,
                "sent": {"messages": body["messages"], **({"max_tokens": self.max_tokens} if self.max_tokens else {})},
                # Their names only: a value may be private (cache_salt).
                **({"extra_fields": sorted(self.extra_body)} if self.extra_body else {}),
            }
            try:
                r = await self._call("POST", "/chat/completions", json=body)
            except BaseException as exc:
                record.write("model", **line, error=f"{type(exc).__name__}: {exc}", seconds=record.since(start))
                raise
            if r.status_code >= 400:
                said = f"status {r.status_code}: {self._said(r)}"
                record.write("model", **line, error=said, seconds=record.since(start))
            if r.status_code in (400, 415, 422) and mode != "prompt":
                if self._names_extra_field(r.text):
                    # The server names one of the extra fields: that is the problem, not the output form.
                    raise BrainError(
                        f"{self.provider.name} refused a field from BIOGROUNDER_LLM_EXTRA_BODY "
                        f"({r.status_code}): {self._said(r)}",
                        retry=False,
                    )
                # Perhaps this server does not take that structured-output form: try the next simpler one.
                mode = self.MODES[self.MODES.index(mode) + 1]
                continue
            if r.status_code >= 400:
                # Refused in every form, so the form was not the problem (a text too long, a wrong model
                # name): self.mode stays as it was, and the next request starts from the best form again.
                hint = (
                    " If this is about a request field, check BIOGROUNDER_LLM_EXTRA_BODY."
                    if self.extra_body and r.status_code in (400, 422)
                    else ""
                )
                raise BrainError(
                    f"{self.provider.name} error {r.status_code}: {self._said(r)}{hint}",
                    retry=_may_pass(r.status_code),
                )
            try:
                answer = r.json()
            except ValueError as exc:
                record.write("model", **line, error="the answer is not JSON", seconds=record.since(start))
                raise BrainError(f"{self.provider.name} did not answer with JSON.") from exc
            self.mode = mode  # the form this server answers in
            self.served_model = str(answer.get("model") or "")
            choice = (answer.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            record.write(
                "model",
                **line,
                model_answered=self.served_model,
                reply=message.get("content") or message.get("refusal") or "",
                finish=choice.get("finish_reason"),
                usage=answer.get("usage"),
                seconds=record.since(start),
            )
            if message.get("refusal"):
                raise BrainError("The model declined this request.", retry=False)
            if choice.get("finish_reason") == "length":
                raise BrainError(
                    "The model ran out of output tokens; try a shorter text or raise BIOGROUNDER_MAX_TOKENS.",
                    retry=False,
                )
            return message.get("content") or ""

    async def _parse(self, system: str, stable: str, variable: str, schema):
        await self._ensure_model()
        messages: list[dict] = [{"role": "user", "content": stable + variable}]  # stable first: prefix caching
        for attempt in range(2):
            content = await self._chat(system, messages, schema)
            try:
                return schema.model_validate_json(_json_from(content))
            except ValidationError as exc:
                if attempt:
                    raise BrainError(
                        f"{self.name} did not return a valid structured answer "
                        f"({exc.errors()[0].get('msg', 'invalid')}). Try a larger model."
                    ) from exc
                problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:8])
                messages += [
                    {"role": "assistant", "content": content},
                    {
                        "role": "user",
                        "content": f"That answer did not match the schema ({problems}). "
                        "Reply again with only the corrected JSON object.",
                    },
                ]
        raise BrainError("no valid answer")


def make_brain(settings) -> Brain | None:
    """The brain the settings ask for; None in client mode (the calling AI reasons).
    Raises BrainError with a how-to-fix message when it cannot be set up."""
    from . import credentials

    pid = settings.brain
    if pid == "client":
        return None
    provider = PROVIDERS.get(pid)
    if provider is None:
        raise _SetUp(f"Unknown brain '{pid}'. Use client or one of: {', '.join(PROVIDERS)}.")
    key = credentials.get_key(provider.id, provider.key_env)[0] if provider.key_env else None
    if provider.id == "anthropic":
        import anthropic

        client = anthropic.AsyncAnthropic(api_key=key) if key else anthropic.AsyncAnthropic()  # or ANTHROPIC_AUTH_TOKEN
        return AnthropicBrain(settings.model or "claude-opus-5-5", settings.effort, settings.fallbacks, client)
    base = settings.llm_url or provider.base_url
    if not base:
        raise _SetUp(
            "Set BIOGROUNDER_LLM_URL to the server's OpenAI-compatible base URL (for example http://localhost:8001/v1)."
        )
    if provider.key_env and not key and not provider.local and provider.id != "openai-compatible":
        raise _SetUp(
            f"{provider.name} needs an API key. Get one at {provider.how_to_get}, then run "
            f"`biogrounder keys set {provider.id}` (or set {provider.key_env})."
        )
    extra: dict = {}
    if settings.llm_extra_body:
        try:
            extra = json.loads(settings.llm_extra_body)
        except ValueError as exc:
            raise _SetUp(f"BIOGROUNDER_LLM_EXTRA_BODY is not valid JSON ({exc}).") from exc
        if not isinstance(extra, dict):
            raise _SetUp('BIOGROUNDER_LLM_EXTRA_BODY must be a JSON object, for example {"reasoning_effort": "low"}.')
    said = str(getattr(settings, "llm_timeout", "") or "").strip()
    try:
        seconds = float(said) if said else 300.0
    except ValueError as exc:
        raise _SetUp(f"BIOGROUNDER_LLM_TIMEOUT must be a number of seconds, not '{said}'.") from exc
    return OpenAICompatibleBrain(
        provider,
        settings.model,
        base,
        key,
        timeout=seconds if seconds > 0 else None,  # 0: no limit
        max_tokens=settings.max_tokens,
        extra_body=extra,
    )
