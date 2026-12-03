"""The reasoning steps, run with Claude through the Anthropic API.

Two calls per analysis:
  1. read     - understand the text: what it is, what it does, how, why; list the concepts
                (named and implied) worth grounding, with good search strings.
  2. choose   - for each concept, pick one ID *from the live candidate list* (or none).
The model never invents IDs: step 2 may only pick from candidates the ontology service
returned, and the pipeline rejects anything else.
"""

from __future__ import annotations

import json

import anthropic

from .models import Adjudication, DictionaryEntry, Example, Grounding, Guideline, Reading

READ_SYSTEM = """You are a careful biocurator. You read a description of something biological \
(a gene, protein, variant, pathway, mouse model, phenotype, experiment or paper abstract) and work \
out what it is, what it does, how it does it, and why it does it or why it matters.

Then you list the concepts that should be mapped to ontology terms:
- Concepts named in the text (diseases, phenotypes, processes, functions, locations, anatomy, cell \
types, chemicals, genes, organisms).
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
assay, a reporter gene assay), as opposed to what it measures.

Relations are the connection points: short subject-predicate-object statements such as \
"CFTR | transports | chloride ion" or "loss of DMD | causes | muscle degeneration".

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


def _fmt_examples(examples: list[Example]) -> str:
    if not examples:
        return "(none yet)"
    blocks = []
    for e in examples:
        anns = "\n".join(f"    - {a.mention} -> {a.curie} {a.label}".rstrip() for a in e.annotations)
        blocks.append(
            f"<example id=\"{e.id}\" title=\"{e.title}\">\n"
            f"  text: {e.text.strip()}\n"
            f"  summary: {e.summary}\n  function: {e.function}\n  mechanism: {e.mechanism}\n  why: {e.why}\n"
            f"  expected terms:\n{anns or '    (none)'}\n"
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
    for i, (g, ontos) in enumerate(zip(groundings, ontologies)):
        m = g.mention
        lines.append(
            f"[{i}] \"{m.text}\" kind={m.kind}{' (implied)' if m.implied else ''} query=\"{m.query}\" "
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
            lines.append(f"    - {c.curie} \"{c.label}\"{syn}{definition}{prior}")
    return "\n".join(lines)


class BrainError(RuntimeError):
    pass


class AnthropicBrain:
    def __init__(
        self,
        model: str,
        effort: str = "high",
        fallbacks: str = "default",
        client: anthropic.AsyncAnthropic | None = None,
    ):
        self.model = model
        self.effort = effort
        self.fallbacks = fallbacks
        self.client = client or anthropic.AsyncAnthropic()

    @property
    def name(self) -> str:
        return f"anthropic:{self.model}"

    async def _parse(self, system: str, user: str, schema):
        kwargs = dict(
            model=self.model,
            max_tokens=16000,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            thinking={"type": "adaptive"},
            output_config={"effort": self.effort},
            output_format=schema,
        )
        try:
            if self.fallbacks == "default":
                response = await self.client.beta.messages.parse(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs
                )
            else:
                response = await self.client.beta.messages.parse(**kwargs)
        except anthropic.AuthenticationError as exc:
            raise BrainError("Anthropic credentials were rejected. Check ANTHROPIC_API_KEY.") from exc
        except anthropic.RateLimitError as exc:
            raise BrainError("Anthropic rate limit reached; try again shortly.") from exc
        except anthropic.APIStatusError as exc:
            raise BrainError(f"Anthropic API error {exc.status_code}: {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise BrainError("Could not reach the Anthropic API.") from exc
        if response.stop_reason == "refusal":
            raise BrainError("The model declined this request.")
        if response.stop_reason == "max_tokens":
            raise BrainError("The model ran out of output tokens; try a shorter text.")
        parsed = response.parsed_output
        if parsed is None:
            raise BrainError("The model did not return a valid structured answer.")
        return parsed

    async def read(
        self,
        text: str,
        examples: list[Example],
        guidelines: list[Guideline],
        dictionary: list[DictionaryEntry],
        focus: str | None = None,
        hints: list[dict] | None = None,
    ) -> Reading:
        hint_block = ""
        if hints:
            seen = dict.fromkeys(f"- '{h['text']}' -> {h['curie']} {h.get('label', '')} ({h.get('source', '')})" for h in hints[:60])
            hint_block = (
                "<terms_an_outside_annotator_found>\n" + "\n".join(seen) + "\n</terms_an_outside_annotator_found>\n"
                "(String matches from an outside service, not checked for meaning. Use them to notice concepts you "
                "might miss; ignore ones that do not fit the text.)\n\n"
            )
        user = (
            f"<curation_guidelines>\n{_fmt_guidelines(guidelines)}\n</curation_guidelines>\n\n"
            f"<worked_examples>\n{_fmt_examples(examples)}\n</worked_examples>\n\n"
            f"<dictionary_entries_for_phrases_in_this_text>\n{_fmt_dictionary(dictionary)}\n"
            "</dictionary_entries_for_phrases_in_this_text>\n\n"
            + hint_block
            + (f"<focus>{focus}</focus>\n\n" if focus else "")
            + f"<text>\n{text}\n</text>\n\nRead the text and return the structured reading."
        )
        return await self._parse(READ_SYSTEM, user, Reading)

    async def choose(
        self,
        text: str,
        reading: Reading,
        groundings: list[Grounding],
        ontologies: list[list[str]],
        examples: list[Example],
        guidelines: list[Guideline],
    ) -> Adjudication:
        user = (
            f"<curation_guidelines>\n{_fmt_guidelines(guidelines)}\n</curation_guidelines>\n\n"
            f"<worked_examples>\n{_fmt_examples(examples)}\n</worked_examples>\n\n"
            f"<text>\n{text}\n</text>\n\n"
            f"<reading>\n{json.dumps({k: getattr(reading, k) for k in ('summary', 'function', 'mechanism', 'why')}, indent=1)}\n</reading>\n\n"
            f"<concepts_and_candidates>\n{format_candidates(groundings, ontologies)}\n</concepts_and_candidates>\n\n"
            "Return one decision per concept."
        )
        return await self._parse(CHOOSE_SYSTEM, user, Adjudication)
