"""Task 1: extract and rank keyterms from a .pptx for Cartesia Ink-2.

Usage:
    python -m src.keyterms [path/to/deck.pptx] [--keywords keywords.txt] [--out keyterms.json]
                           [--max-terms 100] [--max-chars 1000]

With no path, uses pptx_path from config.yaml. Output: keyterms.json (see docs/DECISIONS.md for limits).

keywords.txt (optional; path from --keywords or keywords_path in config.yaml) holds your own terms:
  one term per line, exact spelling wanted in the transcript; blank lines and lines starting with # ignored;
  a line starting with "-" EXCLUDES that term from the deck-derived list (e.g. "-Online").
Your terms are always included first and count toward the same 100-term / 1,000-char budget.

Ranking is heuristic (no NLP dependencies). Candidate kinds, strongest first:
  acronym  CRISPR, GPU, NIH            mixed  AlphaFold2, mRNA, p53
  rare     words absent from the system dictionary (names, coined terms, jargon)
  name     runs of Capitalized words in body text ("Janelia Research Campus")
  topic    long dictionary words that recur in the deck (weak; fill leftover budget)
Terms from speaker notes and slide titles get a bonus (notes = what you actually say).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
DICT_PATH = Path("/usr/share/dict/words")

KIND_WEIGHT = {"acronym": 3.0, "mixed": 3.0, "rare": 3.0, "name": 2.0, "topic": 0.5}

# Words that are never useful keyterms even if capitalized / absent from the dictionary.
STOPWORDS = set(
    """a an and are as at be but by for from has have he her his i if in into is it its of on or our
    she so than that the their them then there these they this to was we were what when which who will
    with you your not no yes can may also etc vs via per""".split()
)
CONNECTORS = {"of", "de", "van", "von", "der", "da", "di", "la", "le", "and", "for", "the", "in", "on"}

TOKEN_RE = re.compile(r"[^\W\d_][\w]*(?:[-'’][\w]+)*")  # unicode letters, so "Hernández" stays whole
URL_RE = re.compile(r"(https?://\S+|www\.\S+|\S+@\S+\.\S+)")
ROMAN_RE = re.compile(r"^[IVXLCDM]+$")


# ---------------------------------------------------------------------------
# Deck reading
# ---------------------------------------------------------------------------
@dataclass
class Chunk:
    text: str
    slide: int          # 1-based
    where: str          # "title" | "body" | "notes"


def _iter_shapes(shapes) -> Iterator:
    for sh in shapes:
        yield sh
        if sh.shape_type == 6 and hasattr(sh, "shapes"):  # MSO_SHAPE_TYPE.GROUP
            yield from _iter_shapes(sh.shapes)


def _clean(text: str) -> str:
    """Paragraph text with soft line breaks (\x0b) and other control chars turned into spaces."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()


def read_deck(path: Path) -> Tuple[List[Chunk], int]:
    from pptx import Presentation  # local import so --help works without the dep

    prs = Presentation(str(path))
    chunks: List[Chunk] = []
    n = 0
    for n, slide in enumerate(prs.slides, start=1):
        title_shape = slide.shapes.title
        title_id = title_shape.shape_id if title_shape is not None else None
        for sh in _iter_shapes(slide.shapes):
            where = "title" if sh.shape_id == title_id else "body"
            if sh.has_text_frame:
                for p in sh.text_frame.paragraphs:
                    t = _clean(p.text)
                    if t:
                        chunks.append(Chunk(t, n, where))
            if getattr(sh, "has_table", False) and sh.has_table:
                for row in sh.table.rows:
                    for cell in row.cells:
                        for p in cell.text_frame.paragraphs:
                            t = _clean(p.text)
                            if t:
                                chunks.append(Chunk(t, n, "body"))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            for line in slide.notes_slide.notes_text_frame.text.splitlines():
                if line.strip():
                    chunks.append(Chunk(line.strip(), n, "notes"))
    return chunks, n


# ---------------------------------------------------------------------------
# Candidate extraction
# ---------------------------------------------------------------------------
def load_dictionary() -> Set[str]:
    if not DICT_PATH.exists():
        print(f"warning: {DICT_PATH} not found; rare-word detection disabled, results will be noisier",
              file=sys.stderr)
        return set()
    return {w.strip().lower() for w in DICT_PATH.read_text(errors="ignore").splitlines() if w.strip()}


IRREGULAR = set("""began begun chose chosen gave given took taken made went gone saw seen found kept left held told
    thought brought built selves lives wives knives ran sat stood understood showed shown grew grown drew drawn
    wrote written spoke spoken led fed fell fallen felt lost paid sent spent met meant""".split())


def in_dict(word: str, d: Set[str]) -> bool:
    """True if word (or a simple inflection / possessive of it) is a dictionary word."""
    w = word.lower().replace("’", "'")
    if w.endswith("'s"):
        w = w[:-2]
    if w in d or w in IRREGULAR:
        return True
    for suf, add in (("ies", "y"), ("ied", "y"), ("ier", "y"), ("iest", "y"), ("ically", "ic"), ("ization", "ize")):
        if w.endswith(suf) and w[: -len(suf)] + add in d:
            return True
    for suf in ("s", "es", "ed", "d", "ing", "ly", "er", "ers", "al", "ness", "ment", "ments", "able"):
        if w.endswith(suf) and len(w) - len(suf) >= 2:
            stem = w[: -len(suf)]
            if stem in d or stem + "e" in d or (len(stem) > 2 and stem[-1] == stem[-2] and stem[:-1] in d):
                return True
    return False


def classify_word(tok: str, d: Set[str]) -> Optional[str]:
    """Return a kind for a single token, or None if it is not a keyterm candidate."""
    base = tok.replace("’", "'")
    if base.endswith("'s"):
        base = base[:-2]
    letters = re.sub(r"[\W\d_]", "", base)
    if len(base) < 2 or base.lower() in STOPWORDS or ROMAN_RE.match(base):
        return None
    if re.search(r"\d{4,}", base) or re.fullmatch(r"[a-z]{4,}\d+", base):  # ids / file names, not speech
        return None
    if "-" in base:  # hyphenated: keep if any part is itself interesting
        parts = [p for p in base.split("-") if p]
        return next((k for k in (classify_word(p, d) for p in parts) if k in ("acronym", "mixed", "rare")), None)
    if len(letters) >= 2 and base.isupper() and not (in_dict(base, d) and len(base) > 4):
        return "acronym"
    has_digit = any(c.isdigit() for c in base)
    if (has_digit and letters) or (any(c.isupper() for c in base[1:]) and any(c.islower() for c in base)):
        return "mixed"
    if len(base) >= 4 and not in_dict(base, d):
        return "rare"
    if len(base) >= 9:
        return "topic"
    return None


@dataclass
class Stat:
    forms: Counter = field(default_factory=Counter)
    kind: str = "rare"
    count: int = 0
    slides: Set[int] = field(default_factory=set)
    in_title: bool = False
    in_notes: bool = False

    def add(self, form: str, kind: str, chunk: Chunk) -> None:
        self.forms[form] += 1
        self.kind = kind
        self.count += 1
        self.slides.add(chunk.slide)
        self.in_title |= chunk.where == "title"
        self.in_notes |= chunk.where == "notes"


def extract(chunks: Iterable[Chunk], d: Set[str]) -> Dict[str, Stat]:
    stats: Dict[str, Stat] = defaultdict(Stat)
    phrase_counts: Counter = Counter()
    phrase_parts: Dict[str, List[str]] = {}

    for ch in chunks:
        text = URL_RE.sub(" ", ch.text)
        toks = [(m.group(0), m.start()) for m in TOKEN_RE.finditer(text)]

        for tok, _ in toks:
            kind = classify_word(tok, d)
            if kind:
                form = tok.replace("’", "'")
                if form.endswith("'s"):
                    form = form[:-2]
                stats[form.lower()].add(form, kind, ch)

        # Capitalized runs -> name phrases (skip titles: Title Case makes everything look like a name).
        if ch.where == "title" or len(toks) < 2:
            continue
        i = 0
        while i < len(toks):
            tok, pos = toks[i]
            if not tok[0].isupper() or tok.lower() in STOPWORDS:
                i += 1
                continue
            j = i
            while j + 1 < len(toks):
                nxt = toks[j + 1][0]
                if nxt[0].isupper() and nxt.lower() not in STOPWORDS:
                    j += 1
                elif (nxt.lower() in CONNECTORS and j + 2 < len(toks) and toks[j + 2][0][0].isupper()
                      and nxt.lower() not in ("and", "for", "the", "in", "on")):
                    j += 2
                else:
                    break
            run = [t for t, _ in toks[i : j + 1]]
            at_start = i == 0 or text[: pos].rstrip().endswith((".", ":", "!", "?", "•", "-", "–"))
            if at_start and in_dict(run[0], d):  # leading capital is just sentence case ("Today ...")
                run = run[1:]
            while run and run[0].lower() in STOPWORDS:
                run = run[1:]
            if len(run) >= 2 and len(run) <= 4:
                phrase = " ".join(run)
                phrase_counts[phrase.lower()] += 1
                phrase_parts[phrase.lower()] = run
                stats[phrase.lower()].add(phrase, "name", ch)
            i = j + 1

    # A name phrase made only of ordinary dictionary words must recur to count (filters "Key Findings").
    for key, parts in phrase_parts.items():
        all_plain = all(in_dict(p, d) and classify_word(p, d) is None for p in parts)
        if all_plain and phrase_counts[key] < 2:
            del stats[key]
            continue
        # Don't double-spend budget: drop single words whose occurrences are (almost) all inside this phrase.
        for p in parts:
            s = stats.get(p.lower())
            if s and s.kind != "name" and s.count <= phrase_counts[key]:
                del stats[p.lower()]
    # Topic words must recur to be worth a slot.
    for k in [k for k, s in stats.items() if s.kind == "topic" and s.count < 4]:
        del stats[k]
    return stats


def score(s: Stat) -> float:
    base = KIND_WEIGHT[s.kind] * (1 + math.log(s.count))
    base *= 1 + 0.5 * s.in_notes + 0.3 * s.in_title
    return round(base + 0.3 * math.log(len(s.slides)), 3)


def load_user_keywords(path: Path) -> Tuple[List[str], Set[str]]:
    """Parse keywords.txt -> (terms to force-include in file order, lowercase terms to exclude)."""
    include: List[str] = []
    exclude: Set[str] = set()
    seen: Set[str] = set()
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("-"):
            exclude.add(line[1:].strip().lower())
        elif line.lower() not in seen:  # exact duplicates are dropped by Cartesia anyway
            seen.add(line.lower())
            include.append(line)
    return include, exclude


def select(stats: Dict[str, Stat], max_terms: int, max_chars: int,
           user_terms: Optional[List[str]] = None,
           exclude: Optional[Set[str]] = None) -> Tuple[List[dict], List[dict], int]:
    user_terms = user_terms or []
    exclude = exclude or set()
    chosen: List[dict] = []
    left: List[dict] = []
    used = 0
    for term in user_terms:  # user terms first, never silently dropped
        if len(chosen) >= max_terms or used + len(term) > max_chars:
            raise ValueError(
                f"your keywords alone exceed the budget ({max_terms} terms / {max_chars} chars); "
                f"first term that does not fit: {term!r}. Shorten keywords.txt.")
        chosen.append({"term": term, "kind": "user", "score": None, "count": 0, "slides": 0,
                       "in_notes": False, "in_title": False})
        used += len(term)
    taken = {t.lower() for t in user_terms}
    ranked = sorted(stats.items(), key=lambda kv: (-score(kv[1]), kv[0]))
    for key, s in ranked:
        term = s.forms.most_common(1)[0][0]
        if key in taken or key in exclude or term.lower() in exclude:
            continue
        row = {"term": term, "kind": s.kind, "score": score(s), "count": s.count,
               "slides": len(s.slides), "in_notes": s.in_notes, "in_title": s.in_title}
        if len(chosen) < max_terms and used + len(term) <= max_chars:
            chosen.append(row)
            used += len(term)
        else:
            left.append(row)
    return chosen, left[:40], used


# ---------------------------------------------------------------------------
def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pptx", nargs="?", type=Path, help="deck path (default: pptx_path in config.yaml)")
    ap.add_argument("--keywords", type=Path, help="extra terms .txt (default: keywords_path in config.yaml)")
    ap.add_argument("--out", type=Path, default=ROOT / "keyterms.json")
    ap.add_argument("--max-terms", type=int, default=100)
    ap.add_argument("--max-chars", type=int, default=1000)
    args = ap.parse_args(argv)

    import yaml
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    path = args.pptx or Path(str(cfg.get("pptx_path") or "")).expanduser()
    if not path.is_file():
        print(f"deck not found: {path}", file=sys.stderr)
        return 1

    kw_path = args.keywords
    explicit = kw_path is not None
    if kw_path is None and cfg.get("keywords_path"):
        kw_path = Path(str(cfg["keywords_path"])).expanduser()
        if not kw_path.is_absolute():
            kw_path = ROOT / kw_path
    user_terms: List[str] = []
    exclude: Set[str] = set()
    if kw_path is not None:
        if kw_path.is_file():
            user_terms, exclude = load_user_keywords(kw_path)
        elif explicit:
            print(f"keywords file not found: {kw_path}", file=sys.stderr)
            return 1
        else:
            print(f"note: no keywords file at {kw_path} (skipping)", file=sys.stderr)

    t0 = time.time()
    chunks, n_slides = read_deck(path)
    d = load_dictionary()
    stats = extract(chunks, d)
    try:
        chosen, runners_up, used = select(stats, args.max_terms, args.max_chars, user_terms, exclude)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    out = {
        "source_deck": path.name,
        "keywords_file": kw_path.name if user_terms or exclude else None,
        "slides": n_slides,
        "limits": {"max_terms": args.max_terms, "max_chars": args.max_chars},
        "total_chars": used,
        "keyterms": [r["term"] for r in chosen],          # <- what the STT client loads
        "details": chosen,
        "runners_up": runners_up,                         # just missed the cut; for your review
    }
    args.out.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n")

    kinds = Counter(r["kind"] for r in chosen)
    print(f"{path.name}: {n_slides} slides, {len(chunks)} text chunks, {len(stats)} candidates "
          f"({time.time() - t0:.1f}s)")
    print(f"user keywords: {len(user_terms)} included, {len(exclude)} excluded")
    print(f"selected {len(chosen)} terms, {used}/{args.max_chars} chars; kinds: {dict(kinds)}")
    print(f"wrote {args.out}\n")
    for r in chosen:
        flags = ("N" if r["in_notes"] else "-") + ("T" if r["in_title"] else "-")
        if r["kind"] == "user":
            print(f"  {r['term']:<32} user")
        else:
            print(f"  {r['term']:<32} {r['kind']:<8} x{r['count']:<3} s{r['slides']:<3} {flags}  {r['score']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
