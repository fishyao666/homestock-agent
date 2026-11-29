"""Lexical scoring for the local product catalog."""
import math
import re
import unicodedata
from collections import Counter

TOKEN = re.compile(r'[\u3400-\u9fff]+|[a-z]+|\d+(?:\.\d+)?')


def tokens(text):
    for word in TOKEN.findall(unicodedata.normalize('NFKC', text).casefold()):
        if '\u3400' <= word[0] <= '\u9fff':
            yield from word
            yield from (word[index:index + 2] for index in range(len(word) - 1))
        else:
            yield word


def bm25(query, documents):
    terms = sorted(set(tokens(query)))
    counts = [Counter(tokens(document)) for document in documents]
    if not counts:
        return []
    lengths = [sum(counter.values()) for counter in counts]
    average = sum(lengths) / len(lengths) or 1
    scores = [0.0] * len(counts)
    for term in terms:
        frequency = sum(term in counter for counter in counts)
        weight = math.log1p((len(counts) - frequency + 0.5) / (frequency + 0.5))
        for index, counter in enumerate(counts):
            count = counter[term]
            norm = 1.2 * (0.25 + 0.75 * lengths[index] / average)
            scores[index] += weight * count * 2.2 / (count + norm)
    return scores
