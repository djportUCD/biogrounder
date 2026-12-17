"""Checks that need no model: is a chosen term supported by the text, and how good is an answer
against a worked example (what must be found, what must not, and how near the misses were).

Scoring follows common practice for concept normalisation (document-level ID-set precision,
recall and F1, as in BioCreative V CDR), plus the Jaccard index OntoGPT reports, a count of
forbidden IDs found, and a "lenient" recall that gives half credit when the answer chose the parent
or a child of the expected term instead of the term itself.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterable, Mapping

from .models import Annotation, Example, TextSupport
from .textsim import _NEGATORS, fold, is_abbreviation, normalize, plain, rests_on_abbreviation, singular


def norm(text: str) -> str:
    """Lower case, punctuation turned into spaces, plurals folded, accents removed and Greek letters spelled
    out (the same folding the search uses): 'Goblet cells' and 'goblet cell' compare equal."""
    return normalize(text)


def _contains(haystack: str, needle: str) -> bool:
    """Whole-word containment on normalised text ('ob' does not match inside 'obese')."""
    n = norm(needle)
    return bool(n) and f" {n} " in f" {haystack} "


def _names(text: str, folded: str, name: str) -> bool:
    """Is this label or synonym in the text? For a short acronym the plural is not folded: 'AIDS' is not the
    plural of 'aid', nor 'ARMS' of 'arm'. Case is still ignored, as a gene symbol's differs by species."""
    if 1 < len(name) <= 5 and name.isupper() and name.isalnum():
        return f" {plain(name)} " in f" {plain(text)} "
    return _contains(folded, name)


_PIECE = re.compile(r"[^\W_]+|[,/&]")  # a word, or a mark that separates the items of a list
_CLAUSE = re.compile(r"[.;:!?()\[\]{}\n\r]+")
_LIST_MARKS = frozenset([",", "/", "&", "and", "or"])
_JOINS = _LIST_MARKS - {","}  # a comma alone does not make a list: 'In mice, liver weight'
# A word between the two parts that shows they are not items of one list: a verb, a preposition, a negation.
_NOT_A_LIST = frozenset(
    [
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "has",
        "have",
        "had",
        "do",
        "does",
        "did",
        "the",
        "a",
        "an",
        "of",
        "in",
        "on",
        "at",
        "to",
        "with",
        "without",
        "for",
        "by",
        "from",
        "that",
        "which",
        "who",
        "whose",
        "not",
        "no",
        "nor",
        "but",
        "than",
        "as",
        "into",
        "via",
        "per",
        "versus",
        "vs",
    ]
)
_GAP = 6  # the most words and marks between the two parts
# Before the first part, a word that says the thing is absent or as it should be.
_DENIED = _NEGATORS | {"normal", "without"}


def across_a_list(text: str, phrase: str) -> bool:
    """Is this phrase said across a list, its words not side by side? 'Th17 differentiation and response'
    says 'Th17 response' (the first word is shared), and 'ocular and auditory toxicity' says 'ocular
    toxicity' (the last one is). The phrase must split into two runs of words that stand in one clause, with
    only other items of the list between them.

    It reads words, not grammar, so it is support of the weakest kind only. 'In mice, liver and kidney
    weights fell' looks like the list 'liver, kidney and lung weights', and passes for 'mice weight'."""
    words = norm(phrase).split()
    if len(words) < 2 or any(w in _JOINS for w in words):
        return False
    for clause in _CLAUSE.split(fold(text)):
        raw = _PIECE.findall(clause)
        folded = [singular(p) for p in raw]
        for k in range(1, len(words)):
            head, tail = words[:k], words[k:]
            ends = {j for j in range(len(raw) - len(tail) + 1) if folded[j : j + len(tail)] == tail}
            if not ends:
                continue
            for i in range(len(raw) - k + 1):
                if folded[i : i + k] != head or (i and raw[i - 1] in _DENIED):
                    continue  # 'normal growth and developmental delay' does not say 'growth delay'
                for j in range(i + k + 2, i + k + _GAP + 1):  # only the few places a list could reach
                    if j in ends and _is_a_list(raw[i + k : j], raw[j + len(tail) : j + len(tail) + 4]):
                        return True
    return False


def _is_a_list(gap: list[str], after: list[str]) -> bool:
    """Are the words between the two parts of a phrase (and those after it) the rest of one list?"""
    if any(g in _NOT_A_LIST for g in gap) or all(g in _LIST_MARKS for g in gap):
        return False  # a verb or a preposition between them; or nothing but marks: 'mice, and rats'
    if gap[0] in _LIST_MARKS:  # the last word is shared: 'ocular and auditory toxicity'
        return any(g in _JOINS for g in gap)
    if gap[-1] not in _LIST_MARKS:
        return False
    # The first word is shared: 'Th17 differentiation and response'.
    if gap[-1] == ",":
        # 'Th17 differentiation, response and survival': the list goes on after the phrase and has its 'and'
        # there. 'In diabetic mice, kidney weight and function' is not that list.
        return bool(after) and after[0] in _LIST_MARKS and any(g in _JOINS for g in after)
    if len(gap) > 1 and gap[-2] == ",":
        # ', and' ends a list of three or more ('differentiation, survival, and response'); after a single
        # item it starts a new clause: 'Th17 cells proliferated, and response to IL-23 was lost'.
        return "," in gap[:-2]
    return True


# Kinds whose names are written like abbreviations and are names all the same: 'HepG2', '22q11.2'.
NAMED_SHORT = frozenset({"cell_line", "chromosome"})


def needs_a_person(phrase: str, kind: str | None, curie: str) -> bool:
    """May only a person teach what this phrase means? Yes when all it says is a short abbreviation: 'AD', learned
    from a text on Alzheimer disease, is atopic dermatitis in the next."""
    named = kind in NAMED_SHORT or curie.split(":")[0].upper() in ("CELLOSAURUS", "CLO")
    return not named and rests_on_abbreviation(phrase)


def text_support(
    text: str,
    label: str | None,
    synonyms: Iterable[str],
    evidence: str,
    implied: bool,
    mention: str = "",
    kind: str = "",
    own: Iterable[str] = (),
) -> TextSupport:
    """Where the text supports a chosen term, word for word. No model is involved, so this can't be fooled
    by a confident rationale: a quote the model gave that is not in the text counts for nothing.

    'mention' is the weakest support: the words the term was chosen for are in the text, but the term's own
    names are not ('mice' for Mus musculus). It shows the concept was not made up; whether the term is the
    right one for those words is for the choosing step and check_support to say. Words said across a list
    count too: 'Th17 differentiation and response' supports the mention 'Th17 response'.

    'abbreviation': of the term's names, only a short abbreviation is in the text. 'p38' is a synonym of
    POLDIP2 too, so it does not say which is meant. `own` are names that count however short they are (a gene's
    official symbol)."""
    t = norm(text)
    if label and _names(text, t, label):
        return "label"
    said = [s for s in synonyms if len(norm(s)) > 2 and _names(text, t, s)]
    if any(kind in NAMED_SHORT or s in own or not is_abbreviation(s) for s in said):
        return "synonym"
    if said:
        return "abbreviation"
    if evidence and spans_of(evidence) and all(_contains(t, s) for s in spans_of(evidence)):
        return "quote"
    if implied:
        return "implied"
    return "mention" if mention and (_contains(t, mention) or across_a_list(text, mention)) else "none"


def in_text(text: str, phrase: str) -> bool:
    """Is this phrase in the text, word for word (after the same folding)?"""
    return _contains(norm(text), phrase)


_ELLIPSIS = re.compile(r"\s*(?:\u2026|\.\.\.+|\[\s*\.\.\.\s*\])\s*")  # 'span … span', 'span ... span', '[...]'


def spans_of(quote: str) -> list[str]:
    """The spans a quote is made of: one, or several joined by an ellipsis where words were left out."""
    return [s.strip(" ,;") for s in _ELLIPSIS.split(quote) if s.strip(" ,;")]


def spans_not_in(text: str, quote: str) -> list[str]:
    """The spans of a quote that are not in the text word for word: none when it is. Punctuation and spacing
    do not count ('cells , from mice' is 'cells, from mice')."""
    folded = norm(text)
    return [s for s in spans_of(quote) if not _contains(folded, s)]


# Strongest first. 'annotator' is set by the pipeline when an outside text annotator found the same ID.
SUPPORT_ORDER = ("label", "synonym", "quote", "annotator", "abbreviation", "mention", "implied", "none")
# Weaker than an annotator that found the same ID in the text.
BELOW_ANNOTATOR = ("abbreviation", "mention", "none")
# The text names the term, or an outside annotator found it there. With any other support the choice rests
# on the model's judgement alone, and its confidence is not evidence: such terms get a backward check.
NAMED = ("label", "synonym", "annotator")


def unsupported_reason(a: Annotation) -> str:
    """The review reason for a chosen term that nothing in the text supports."""
    quote = " The quoted evidence is not in the text either." if a.evidence else ""
    return (
        f"'{a.mention}' -> {a.curie}: the text contains neither these words nor the term's label or a synonym." + quote
    )


# ---------------------------------------------------------------- scoring one answer against an example
def _same(curie: str, targets: set[str], equivalents: Mapping[str, str]) -> str | None:
    """The predicted ID that matches one of the targets directly or through a cross-reference."""
    for t in targets:
        if t == curie:
            return curie
    for t in targets:
        if t in equivalents and equivalents[t] == curie:
            return curie
    return None


SIMILAR = 0.6  # Jaccard over PHENIO ancestors: about 0.97 for parent and child, 0.3 for unrelated terms


def nearness(
    a: str,
    b: str,
    ancestors: Mapping[str, set[str]],
    parents: Mapping[str, set[str]],
    similarity: Mapping[tuple[str, str], float] | None = None,
) -> str | None:
    """How predicted term a relates to expected term b: broader, narrower or sibling in the ontology's own
    hierarchy, else similar (close by semantic similarity, e.g. the mouse MP term for a human HP one), or None."""
    if a in ancestors.get(b, set()):
        return "broader"
    if b in ancestors.get(a, set()):
        return "narrower"
    if parents.get(a, set()) & parents.get(b, set()):
        return "sibling"
    if similarity and similarity.get((a, b), 0.0) >= SIMILAR:
        return "similar"
    return None


def score_example(
    example: Example,
    annotations: list[Annotation],
    ancestors: Mapping[str, set[str]] | None = None,
    parents: Mapping[str, set[str]] | None = None,
    similarity: Mapping[tuple[str, str], float] | None = None,
) -> dict:
    """Score one answer. 'annotations' is what the system (or an AI in client mode) chose for example.text."""
    ancestors, parents = ancestors or {}, parents or {}
    chosen = [a for a in annotations if a.curie]
    predicted = {a.curie for a in chosen if a.curie}
    equivalents: dict[str, str] = {}  # an equivalent ID -> the predicted ID it belongs to
    for a in chosen:
        for x in a.xrefs:
            equivalents[x] = a.curie  # type: ignore[assignment]

    # Exact IDs first, so a term that also accepts another term's ID can't take it from that term.
    hits: dict[int, str] = {i: e.curie for i, e in enumerate(example.annotations) if e.curie in predicted}
    used: set[str] = set(hits.values())
    for i, exp in enumerate(example.annotations):
        if i in hits:
            continue
        targets = {exp.curie, *exp.acceptable}
        hit = next((p for p in sorted(predicted - used) if _same(p, targets, equivalents)), None)
        hit = hit or next((equivalents[t] for t in targets if t in equivalents and equivalents[t] not in used), None)
        if hit:
            used.add(hit)
            hits[i] = hit
    found, missed = [], []
    for i, exp in enumerate(example.annotations):
        if i in hits:
            found.append({"expected": exp.curie, "label": exp.label, "found_as": hits[i], "kind": exp.kind})
        else:
            missed.append(exp)

    forbidden_found = []
    for f in example.forbidden:
        if f.curie and (f.curie in predicted or f.curie in equivalents):
            forbidden_found.append({"curie": f.curie, "reason": f.reason})
        elif f.mention and not f.curie:
            for a in chosen:
                # Every phrase of the text that was given this ID counts, not only the one the annotation is named for.
                if norm(f.mention) and any(_contains(norm(m), f.mention) for m in (a.mention, *a.other_mentions)):
                    forbidden_found.append({"mention": f.mention, "grounded_as": a.curie, "reason": f.reason})

    extra = sorted(predicted - used)
    near_misses, half_credit = [], 0.0
    extra_detail = []
    for p in extra:
        rel = None
        for exp in missed:
            rel = nearness(p, exp.curie, ancestors, parents, similarity)
            if rel:
                near_misses.append(
                    {
                        "expected": exp.curie,
                        "label": exp.label,
                        "chosen": p,
                        "chosen_is": rel,
                        **(
                            {"similarity": similarity[(p, exp.curie)]}
                            if similarity and (p, exp.curie) in similarity
                            else {}
                        ),
                    }
                )
                if rel in ("broader", "narrower"):
                    half_credit += 0.5
                break
        extra_detail.append(
            {
                "curie": p,
                "label": next((a.label for a in chosen if a.curie == p), None),
                "near": rel,
                "forbidden": any(x.get("curie") == p for x in forbidden_found),
            }
        )
    half_credit = min(half_credit, 0.5 * len(missed))

    # Each chosen term, with what the example can say of it: right (an expected term), wrong (forbidden, or
    # chosen in place of an expected term), or not judged (examples list the key terms, not every one).
    in_place = {n["chosen"] for n in near_misses}
    by_id = {x["curie"] for x in forbidden_found if x.get("curie")}
    by_phrase = {x["grounded_as"] for x in forbidden_found if x.get("grounded_as")}

    def judged(a: Annotation) -> str | None:
        if a.curie in by_id or by_id & set(a.xrefs):
            return "wrong"
        if a.curie in used:  # an expected term, whatever other phrase was also given its ID
            return "right"
        return "wrong" if a.curie in in_place or a.curie in by_phrase else None

    picks = [
        {
            "curie": a.curie,
            # The model's own confidence: what a failed backward check lowered is reported separately.
            "confidence": a.confidence if a.model_confidence is None else a.model_confidence,
            "confidence_after_check": a.confidence,
            "text_support": a.text_support,
            "backward_check": a.backward_check,
            "judged": judged(a),
        }
        for a in chosen
    ]

    tp, fp, fn = len(found), len(extra), len(missed)
    union = tp + fp + fn or 1  # a matched pair (expected, found as) counts once
    return {
        "example": example.id,
        "expected": len(example.annotations),
        "found": found,
        "missed": [{"curie": m.curie, "label": m.label, "kind": m.kind, "mention": m.mention} for m in missed],
        "extra": extra_detail,
        "near_misses": near_misses,
        "forbidden_found": forbidden_found,
        "unsupported_by_text": [a.curie for a in chosen if a.text_support == "none"],
        "picks": picks,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "half_credit": half_credit,
        "precision": round(tp / (tp + fp), 3) if tp + fp else None,
        "recall": round(tp / (tp + fn), 3) if tp + fn else None,
        "jaccard": round(tp / union, 3),
        "passed": not missed and not forbidden_found,
    }


BANDS = (0.0, 0.4, 0.6, 0.7, 0.8, 0.9)  # lower edges of the confidence bands reported
ENOUGH = 10  # right and wrong terms each, before saying whether confidence separates them


def confidence_report(picks: list[dict], threshold: float) -> dict:
    """Does this model's confidence tell a right term from a wrong one? `picks` are chosen terms, each with
    its confidence and `judged` ("right", "wrong" or None when the reference cannot say).

    separation is the chance that a right term has a higher confidence than a wrong one (ties count half):
    1.0 is perfect, 0.5 is a coin toss. It is worked out on the model's own confidence; after_check gives the
    same for the confidence as the run reports it, once a failed backward check has lowered it. The same split
    is given by text support and by the backward check, the two signals that do not come from the model's
    opinion of its own answer."""
    judged = [p for p in picks if p.get("judged") in ("right", "wrong")]

    def separated(key: str) -> float | None:
        right = [p.get(key, p["confidence"]) for p in judged if p["judged"] == "right"]
        wrong = [p.get(key, p["confidence"]) for p in judged if p["judged"] == "wrong"]
        pairs = len(right) * len(wrong)
        return round(sum((r > w) + 0.5 * (r == w) for r in right for w in wrong) / pairs, 3) if pairs else None

    def tally(rows: list[dict]) -> dict:
        right = sum(1 for p in rows if p["judged"] == "right")
        return {
            "right": right,
            "wrong": len(rows) - right,
            "share_right": round(right / len(rows), 3) if rows else None,
        }

    def split(key: str, missing: str) -> dict:
        groups: dict[str, list[dict]] = {}
        for p in judged:
            groups.setdefault(p.get(key) or missing, []).append(p)
        return {k: tally(v) for k, v in sorted(groups.items())}

    right = [p["confidence"] for p in judged if p["judged"] == "right"]
    wrong = [p["confidence"] for p in judged if p["judged"] == "wrong"]
    separation = separated("confidence")
    final = [p.get("confidence_after_check", p["confidence"]) for p in judged]
    lowered = any(f != p["confidence"] for f, p in zip(final, judged, strict=True))
    edges = [*BANDS, 1.0001]
    bands = [
        {"from": lo, "to": min(hi, 1.0), **tally([p for p in judged if lo <= p["confidence"] < hi])}
        for lo, hi in itertools.pairwise(edges)
    ]
    counts = f"{len(right)} right, {len(wrong)} wrong"
    if len(right) < ENOUGH or len(wrong) < ENOUGH:
        reading = (
            f"Too few judged terms ({counts}) to say whether this model's confidence separates right from "
            "wrong. `biogrounder benchmark <corpus> --mode full` judges many more."
        )
    elif separation >= 0.75:
        reading = (
            f"For this model a right term usually had the higher confidence (separation {separation}, "
            f"{counts}): the review threshold is doing useful work."
        )
    elif separation >= 0.6:
        reading = (
            f"For this model confidence separated right from wrong only weakly (separation {separation}, "
            f"{counts}; 0.5 is a coin toss). Look at text_support and backward_check before the confidence."
        )
    else:
        reading = (
            f"For this model confidence did not separate right from wrong (separation {separation}, {counts}; "
            "0.5 is a coin toss). Do not sort or filter by it; go by text_support and backward_check."
        )
    return {
        "judged": len(judged),
        "not_judged": len(picks) - len(judged),
        "threshold": threshold,
        "at_or_above_threshold": tally([p for p in judged if p["confidence"] >= threshold]),
        "below_threshold": tally([p for p in judged if p["confidence"] < threshold]),
        "bands": [b for b in bands if b["right"] or b["wrong"]],
        "separation": separation,
        **(
            {
                "after_check": {
                    "separation": separated("confidence_after_check"),
                    "at_or_above_threshold": tally([p for p, f in zip(judged, final, strict=True) if f >= threshold]),
                    "below_threshold": tally([p for p, f in zip(judged, final, strict=True) if f < threshold]),
                }
            }
            if lowered
            else {}
        ),
        "by_text_support": split("text_support", "none"),
        "by_backward_check": split("backward_check", "not checked"),
        "reading": reading,
    }


def summarize(rows: list[dict], threshold: float | None = None) -> dict:
    """Micro-averaged totals over scored examples (rows with an 'error' are counted separately). With the
    review threshold, also whether confidence told the right terms from the wrong ones."""
    scored = [r for r in rows if "error" not in r]
    tp = sum(r["tp"] for r in scored)
    fp = sum(r["fp"] for r in scored)
    fn = sum(r["fn"] for r in scored)
    half = sum(r["half_credit"] for r in scored)
    p = tp / (tp + fp) if tp + fp else 0.0
    r_ = tp / (tp + fn) if tp + fn else 0.0
    by_kind: dict[str, dict[str, int]] = {}
    for r in scored:
        for f in r["found"]:
            by_kind.setdefault(f["kind"] or "other", {"found": 0, "missed": 0})["found"] += 1
        for m in r["missed"]:
            by_kind.setdefault(m["kind"] or "other", {"found": 0, "missed": 0})["missed"] += 1
    return {
        "examples": len(rows),
        "errors": len(rows) - len(scored),
        "passed": sum(1 for r in scored if r["passed"]),
        "precision": round(p, 3),
        "recall": round(r_, 3),
        "f1": round(2 * p * r_ / (p + r_), 3) if p + r_ else 0.0,
        "lenient_recall": round((tp + half) / (tp + fn), 3) if tp + fn else 0.0,
        "forbidden_found": sum(len(r["forbidden_found"]) for r in scored),
        "unsupported_by_text": sum(len(r["unsupported_by_text"]) for r in scored),
        "recall_by_kind": {k: round(v["found"] / (v["found"] + v["missed"]), 3) for k, v in sorted(by_kind.items())},
        **(
            {"confidence": confidence_report([p for r in scored for p in r.get("picks", [])], threshold)}
            if threshold is not None
            else {}
        ),
    }


SCORING_NOTE = (
    "precision/recall/f1: exact IDs (or an accepted equivalent) against each example's expected terms. "
    "lenient_recall: half credit when the parent or a child of an expected term was chosen instead. "
    "forbidden_found: IDs or phrases the example says must not be in the answer; these are real errors. "
    "'extra' terms are not necessarily wrong: examples list the key terms, not every possible one; "
    "'near' says how an extra term relates to a missed one (broader, narrower, sibling in the ontology; "
    "similar: close by Monarch semantic similarity, e.g. the mouse term for a human one). "
    "unsupported_by_text: chosen terms the text does not support word for word (text_support 'none'). "
    "confidence: whether the model's confidence told right terms from wrong ones. Right is an expected term; "
    "wrong is a forbidden one or one chosen in place of an expected term; other extra terms are not judged."
)
