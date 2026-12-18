from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from typing import TYPE_CHECKING

from app.models.vector_store import date_to_int, vector_store

if TYPE_CHECKING:
    from fastembed import TextEmbedding

EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
TOKEN_PATTERN = re.compile(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*|[\u3400-\u9fff]+")


@dataclass(frozen=True)
class VectorRecord:
    embedding_id: str
    text: str
    category: str
    effective_from: date
    effective_to: date | None
    policy_version: str


def terms(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).lower()
    tokens = []
    for part in TOKEN_PATTERN.findall(normalized):
        if part.isascii():
            if len(part) <= 96:
                tokens.append(part)
        else:
            tokens.extend(part)
            tokens.extend(part[index:index + 2] for index in range(len(part) - 1))
    return tokens


@lru_cache
def embedding_model() -> TextEmbedding:
    from fastembed import TextEmbedding

    return TextEmbedding(EMBEDDING_MODEL, cache_dir="/tmp/adops-embeddings", threads=2)


def write_vectors(items: Iterable[VectorRecord]) -> None:
    batch = list(items)
    if not batch:
        return
    vectors = embedding_model().passage_embed([item.text for item in batch])
    records = [
        {
            "id": item.embedding_id,
            "embedding": vector.tolist(),
            "category": item.category,
            "effective_from": date_to_int(item.effective_from),
            "effective_to": date_to_int(item.effective_to),
            "policy_version": item.policy_version,
        }
        for item, vector in zip(batch, vectors, strict=True)
    ]
    vector_store().store(records)
