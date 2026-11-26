"""BM25 (Okapi) ranking, written out so every term of the formula is visible.

For a query q and a chunk d:

    score(d, q) = Σ over terms t in q of   IDF(t) · f(t,d) · (k1 + 1) / ( f(t,d) + k1 · (1 − b + b · |d| / avgdl) )

* ``f(t,d)``  — how many times t appears in d (term frequency);
* ``|d|``     — length of d in tokens; ``avgdl`` — average chunk length;
* ``IDF(t)``  — ``ln(1 + (N − n(t) + 0.5) / (n(t) + 0.5))``: rare terms weigh more (N chunks, n(t) containing t);
* ``k1``      — saturation: the 10th occurrence of a term adds much less than the 1st (1.5 here);
* ``b``       — length normalisation: long chunks are not favoured just for being long (0.75 here).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence

STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "then",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
        "when",
        "not",
        "no",
        "do",
        "does",
        "above",
        "below",
        "within",
        "must",
    ]
)
TOKEN = re.compile(r"[a-z0-9_]+")


def tokenize(text: str) -> list[str]:
    tokens = []
    for tok in TOKEN.findall(text.lower()):
        if tok in STOPWORDS or len(tok) < 2:
            continue
        # Tiny stemmer: plural/verb suffixes ("errors"→"error", "restarted"→"restart") so phrasing matters less.
        for suffix in ("ing", "ed", "es", "s"):
            if len(tok) > len(suffix) + 3 and tok.endswith(suffix):
                tok = tok[: -len(suffix)]
                break
        tokens.append(tok)
    return tokens


class BM25:
    def __init__(self, documents: Sequence[list[str]], *, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self.docs = [Counter(d) for d in documents]
        self.lengths = [len(d) for d in documents]
        self.avgdl = (sum(self.lengths) / len(self.lengths)) if self.lengths else 0.0
        n_docs = len(documents)
        df: Counter[str] = Counter()
        for d in self.docs:
            df.update(d.keys())
        self.idf = {t: math.log(1 + (n_docs - n + 0.5) / (n + 0.5)) for t, n in df.items()}

    def score(self, query: list[str], index: int) -> float:
        tf, length = self.docs[index], self.lengths[index]
        total = 0.0
        for term in set(query):
            f = tf.get(term, 0)
            if f == 0:
                continue
            norm = self.k1 * (1 - self.b + self.b * length / (self.avgdl or 1.0))
            total += self.idf.get(term, 0.0) * f * (self.k1 + 1) / (f + norm)
        return total
