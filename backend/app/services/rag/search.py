import logging
import math
import re
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from threading import BoundedSemaphore
from time import perf_counter
from unicodedata import normalize
from uuid import uuid4

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.database import mysql_engine
from app.models.policy_index import embedding_model, terms
from app.models.schema import Policy, PolicyChunk, PolicyChunkTerm, RiskLevel
from app.models.vector_store import category_scope, vector_store
from app.services.rag.telemetry import tracing_client

LOGGER = logging.getLogger(__name__)
RECALL_LIMIT = 20
EVIDENCE_LIMIT = 5
RRF_K = 60
PRIMARY_ROUTE_WEIGHT = 1.0
EXPANSION_ROUTE_WEIGHT = 0.5
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="rag-vector")
_slots = BoundedSemaphore(4)


class RagSettings(BaseSettings):
    rag_timeout_ms: int = Field(gt=0)
    rag_min_vector_similarity: float = Field(ge=0, le=1)
    rag_min_bm25_score: float = Field(ge=0)
    rag_min_term_coverage: float = Field(ge=0, le=1)
    rag_min_bm25_matched_terms: int = Field(default=3, ge=1)


@lru_cache
def settings() -> RagSettings:
    return RagSettings()


class Evidence(BaseModel):
    chunk_id: int
    policy_code: str
    clause_no: str
    policy_version: str
    category: str
    heading_path: list[str]
    effective_from: date
    effective_to: date | None
    quote: str
    source_path: str
    start_offset: int
    end_offset: int
    risk_level: RiskLevel
    bm25_score: float
    vector_score: float | None
    rerank_score: float
    routes: list[str]


@dataclass(frozen=True)
class HydratedChunk:
    chunk_id: int
    embedding_id: str
    policy_code: str
    clause_no: str
    policy_version: str
    category: str
    heading_path: list[str]
    effective_from: date
    effective_to: date | None
    content: str
    source_path: str
    start_offset: int
    end_offset: int
    risk_level: RiskLevel


@dataclass(frozen=True)
class SearchResult:
    evidence: list[Evidence]
    trace_id: str
    latency_ms: float
    degraded: str | None
    bm25_hits: int
    vector_hits: int

    @property
    def error_code(self) -> str | None:
        return None if self.evidence else "NO_EVIDENCE"


def rewrite(query: str) -> str:
    query = normalize("NFKC", query)
    query = re.sub(r"^\s*(?:你好[，,\s]+)?(?:请问|想请教|我想问)[，,\s]*", "", query, count=1)
    return " ".join(query.split()).strip(" ?？。")


def _active_policy_filters(category: str | None, as_of: date) -> list:
    clauses = [
        Policy.effective_from <= as_of,
        or_(Policy.effective_to.is_(None), Policy.effective_to > as_of),
    ]
    cats = category_scope(category)
    if cats is not None:
        if len(cats) == 1:
            clauses.append(Policy.category == cats[0])
        else:
            clauses.append(Policy.category.in_(cats))
    return clauses


def bm25_search(
    session: Session,
    query_terms: set[str],
    category: str | None,
    as_of: date,
) -> tuple[dict[int, tuple[float, float, int]], set[int]]:
    """SQL-filtered BM25 Top-K + exact policy/clause ID lookup without loading full corpus into memory."""
    if not query_terms:
        return {}, set()
    filters = _active_policy_filters(category, as_of)

    stats = session.execute(
        select(func.count(PolicyChunk.id), func.avg(PolicyChunk.token_count))
        .join(Policy, Policy.id == PolicyChunk.policy_id)
        .where(*filters)
    ).one()
    doc_count = int(stats[0] or 0)
    if doc_count == 0:
        return {}, set()
    avg_length = float(stats[1] or 1.0)

    ascii_terms = {term for term in query_terms if term.isascii()}
    exact_ids: set[int] = set()
    if ascii_terms:
        exact_stmt = (
            select(PolicyChunk.id)
            .join(Policy, Policy.id == PolicyChunk.policy_id)
            .where(
                *filters,
                or_(
                    func.lower(Policy.policy_code).in_(ascii_terms),
                    func.lower(PolicyChunk.clause_no).in_(ascii_terms),
                ),
            )
            .limit(RECALL_LIMIT)
        )
        exact_ids = set(session.scalars(exact_stmt).all())

    postings_stmt = (
        select(
            PolicyChunkTerm.term,
            PolicyChunkTerm.chunk_id,
            PolicyChunkTerm.frequency,
            PolicyChunk.token_count,
        )
        .join(PolicyChunk, PolicyChunk.id == PolicyChunkTerm.chunk_id)
        .join(Policy, Policy.id == PolicyChunk.policy_id)
        .where(PolicyChunkTerm.term.in_(query_terms), *filters)
    )
    postings: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    for term, chunk_id, frequency, token_count in session.execute(postings_stmt):
        postings[term].append((chunk_id, frequency, token_count))

    scores: dict[int, float] = defaultdict(float)
    counts: dict[int, int] = defaultdict(int)
    k1, b = 1.2, 0.75
    for matches in postings.values():
        idf = math.log1p((doc_count - len(matches) + 0.5) / (len(matches) + 0.5))
        for chunk_id, frequency, length in matches:
            denominator = frequency + k1 * (1 - b + b * length / avg_length)
            scores[chunk_id] += idf * frequency * (k1 + 1) / denominator
            counts[chunk_id] += 1

    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:RECALL_LIMIT]
    lexical = {
        chunk_id: (score, counts[chunk_id] / len(query_terms), counts[chunk_id])
        for chunk_id, score in ranked
    }
    return lexical, exact_ids


def vector_recall(query: str, category: str | None, as_of: date) -> dict[str, float]:
    embedding = next(iter(embedding_model().query_embed(query))).tolist()
    return vector_store().search(embedding, category=category, as_of=as_of, limit=RECALL_LIMIT)


def start_vector(query: str, category: str | None, as_of: date) -> Future | None:
    if not _slots.acquire(blocking=False):
        return None
    try:
        future = _executor.submit(vector_recall, query, category, as_of)
    except BaseException:
        _slots.release()
        raise
    future.add_done_callback(lambda _: _slots.release())
    return future


def collect_vector(future: Future | None, deadline: float) -> tuple[dict[str, float], str | None]:
    if future is None:
        return {}, "vector_busy"
    try:
        remaining = deadline - perf_counter()
        if remaining <= 0:
            raise TimeoutError
        return future.result(timeout=remaining), None
    except TimeoutError:
        future.cancel()
        return {}, "timeout"
    except Exception:
        LOGGER.warning("RAG vector recall failed", exc_info=True)
        return {}, "vector_error"


def hydrate_candidates(
    session: Session,
    chunk_ids: set[int],
    embedding_ids: set[str],
    category: str | None,
    as_of: date,
) -> dict[int, HydratedChunk]:
    """Hydrate only the merged Top-K candidate chunks; never loads Policy.source_text."""
    id_predicates = []
    if chunk_ids:
        id_predicates.append(PolicyChunk.id.in_(chunk_ids))
    if embedding_ids:
        id_predicates.append(PolicyChunk.embedding_id.in_(embedding_ids))
    if not id_predicates:
        return {}
    stmt = (
        select(
            PolicyChunk.id,
            PolicyChunk.embedding_id,
            Policy.policy_code,
            PolicyChunk.clause_no,
            Policy.version,
            Policy.category,
            PolicyChunk.heading_path,
            PolicyChunk.effective_from,
            PolicyChunk.effective_to,
            PolicyChunk.content,
            Policy.source_path,
            PolicyChunk.start_offset,
            PolicyChunk.end_offset,
            PolicyChunk.risk_level,
        )
        .join(Policy, Policy.id == PolicyChunk.policy_id)
        .where(*_active_policy_filters(category, as_of), or_(*id_predicates))
    )
    rows = session.execute(stmt).all()
    return {
        row[0]: HydratedChunk(
            chunk_id=row[0],
            embedding_id=row[1],
            policy_code=row[2],
            clause_no=row[3],
            policy_version=row[4],
            category=row[5],
            heading_path=row[6],
            effective_from=row[7],
            effective_to=row[8],
            content=row[9],
            source_path=row[10],
            start_offset=row[11],
            end_offset=row[12],
            risk_level=row[13],
        )
        for row in rows
    }


def rrf_fuse(
    candidates: dict[int, HydratedChunk],
    lexical: dict[int, tuple[float, float, int]],
    vectors_by_embedding: dict[str, float],
    exact_ids: set[int],
    config: RagSettings,
) -> list[Evidence]:
    """Standard Reciprocal Rank Fusion (k=60) over route-thresholded candidates."""
    vectors: dict[int, float] = {}
    for chunk_id, item in candidates.items():
        sim = vectors_by_embedding.get(item.embedding_id)
        if sim is not None:
            vectors[chunk_id] = sim

    lexical_qualified: list[int] = []
    vector_qualified: list[int] = []
    flags: dict[int, tuple[bool, bool, bool]] = {}

    for chunk_id in candidates:
        bm25_value, coverage, matched = lexical.get(chunk_id, (0.0, 0.0, 0))
        similarity = vectors.get(chunk_id)
        is_exact = chunk_id in exact_ids
        lexical_match = is_exact or (
            bm25_value >= config.rag_min_bm25_score
            and (coverage >= config.rag_min_term_coverage or matched >= config.rag_min_bm25_matched_terms)
        )
        semantic_match = similarity is not None and similarity >= config.rag_min_vector_similarity
        if not (lexical_match or semantic_match):
            continue
        flags[chunk_id] = (is_exact, lexical_match, semantic_match)
        if lexical_match:
            lexical_qualified.append(chunk_id)
        if semantic_match:
            vector_qualified.append(chunk_id)

    lexical_qualified.sort(
        key=lambda cid: (
            -(1 if cid in exact_ids else 0),
            -lexical.get(cid, (0.0, 0.0, 0))[0],
            -lexical.get(cid, (0.0, 0.0, 0))[1],
            cid,
        )
    )
    vector_qualified.sort(key=lambda cid: (-vectors[cid], cid))

    bm25_rank = {cid: rank for rank, cid in enumerate(lexical_qualified, 1)}
    vec_rank = {cid: rank for rank, cid in enumerate(vector_qualified, 1)}

    result: list[Evidence] = []
    for chunk_id, (is_exact, lexical_match, semantic_match) in flags.items():
        item = candidates[chunk_id]
        bm25_value, _, _ = lexical.get(chunk_id, (0.0, 0.0, 0))
        similarity = vectors.get(chunk_id)
        rrf_score = (
            (1.0 if is_exact else 0.0)
            + (1.0 / (RRF_K + bm25_rank[chunk_id]) if lexical_match else 0.0)
            + (1.0 / (RRF_K + vec_rank[chunk_id]) if semantic_match else 0.0)
        )
        routes = (["bm25"] if lexical_match else []) + (["vector"] if semantic_match else [])
        result.append(Evidence(
            chunk_id=chunk_id,
            policy_code=item.policy_code,
            clause_no=item.clause_no,
            policy_version=item.policy_version,
            category=item.category,
            heading_path=item.heading_path,
            effective_from=item.effective_from,
            effective_to=item.effective_to,
            quote=item.content,
            source_path=item.source_path,
            start_offset=item.start_offset,
            end_offset=item.end_offset,
            risk_level=item.risk_level,
            bm25_score=round(bm25_value, 4),
            vector_score=round(similarity, 4) if similarity is not None else None,
            rerank_score=round(rrf_score, 6),
            routes=routes,
        ))

    return sorted(
        result,
        key=lambda entry: (-entry.rerank_score, -(entry.vector_score or 0.0), -entry.bm25_score, entry.chunk_id),
    )[:EVIDENCE_LIMIT]


def fuse_dual_route(
    primary: list[Evidence],
    expansion: list[Evidence],
    *,
    limit: int = EVIDENCE_LIMIT,
) -> list[Evidence]:
    """Weighted RRF fusion of primary (original query) and expansion (planner rewrite) routes.

    With PRIMARY_ROUTE_WEIGHT=1.0 and EXPANSION_ROUTE_WEIGHT=0.5 (RRF_K=60), every primary
    Top-5 hit scores >= 1/65 (0.015385), strictly exceeding the maximum expansion-only score
    0.5/61 (0.008197). Thus expansion can boost dual-confirmed hits toward Top-1 and fill
    vacant slots when primary returns <5 hits, but can never evict a primary Top-5 hit.
    """
    if not expansion:
        return primary[:limit]
    if not primary:
        return [
            entry.model_copy(update={"rerank_score": round(EXPANSION_ROUTE_WEIGHT / (RRF_K + rank), 6)})
            for rank, entry in enumerate(expansion[:limit], 1)
        ]

    primary_by_id = {entry.chunk_id: (rank, entry) for rank, entry in enumerate(primary[:limit], 1)}
    expansion_by_id = {entry.chunk_id: (rank, entry) for rank, entry in enumerate(expansion[:limit], 1)}

    merged: list[Evidence] = []
    for chunk_id in dict.fromkeys((*primary_by_id, *expansion_by_id)):
        p_pair = primary_by_id.get(chunk_id)
        e_pair = expansion_by_id.get(chunk_id)
        score = 0.0
        if p_pair is not None:
            p_rank, p_entry = p_pair
            score += (1.0 if p_entry.rerank_score >= 1.0 else 0.0) + PRIMARY_ROUTE_WEIGHT / (RRF_K + p_rank)
        if e_pair is not None:
            e_rank, e_entry = e_pair
            score += EXPANSION_ROUTE_WEIGHT / (RRF_K + e_rank)

        if p_pair is not None and e_pair is not None:
            _, p_entry = p_pair
            _, e_entry = e_pair
            vec_scores = [v for v in (p_entry.vector_score, e_entry.vector_score) if v is not None]
            routes = [r for r in ("bm25", "vector") if r in set(p_entry.routes) | set(e_entry.routes)]
            entry = p_entry.model_copy(update={
                "bm25_score": max(p_entry.bm25_score, e_entry.bm25_score),
                "vector_score": max(vec_scores) if vec_scores else None,
                "rerank_score": round(score, 6),
                "routes": routes,
            })
        else:
            base = p_pair[1] if p_pair is not None else e_pair[1]
            entry = base.model_copy(update={"rerank_score": round(score, 6)})
        merged.append(entry)

    return sorted(
        merged,
        key=lambda entry: (-entry.rerank_score, -(entry.vector_score or 0.0), -entry.bm25_score, entry.chunk_id),
    )[:limit]


def _search_single(
    session: Session,
    clean_query: str,
    category: str | None,
    target_date: date,
    config: RagSettings,
    deadline: float,
) -> tuple[list[Evidence], str | None, int, int]:
    if perf_counter() >= deadline:
        raise TimeoutError("Retrieval deadline")
    if not clean_query:
        return [], None, 0, 0
    query_terms = {term for term in terms(clean_query) if term.isascii() or len(term) >= 2}
    start = perf_counter()
    future = start_vector(clean_query, category, target_date)
    lexical, exact_ids = bm25_search(session, query_terms, category, target_date)
    vectors, degraded = collect_vector(future, min(deadline, start + config.rag_timeout_ms / 1000))
    if perf_counter() >= deadline:
        raise TimeoutError("Retrieval deadline")
    candidates = hydrate_candidates(
        session,
        set(lexical) | exact_ids,
        set(vectors),
        category,
        target_date,
    )
    evidence = rrf_fuse(candidates, lexical, vectors, exact_ids, config)
    return evidence, degraded, len(lexical), len(vectors)


def search(
    query: str,
    category: str | None = None,
    *,
    expansion_query: str | None = None,
    as_of: date | None = None,
    trace_id: str | None = None,
    deadline: float | None = None,
) -> SearchResult:
    deadline = float("inf") if deadline is None else deadline
    config = settings()
    primary_query = rewrite(query)
    secondary_query = rewrite(expansion_query) if expansion_query else ""
    use_dual = bool(secondary_query and secondary_query != primary_query)
    target_date = as_of or date.today()
    current_trace = trace_id or uuid4().hex
    client = tracing_client()
    observation = client.start_as_current_observation(
        name="adops.rag.search", as_type="span", trace_context={"trace_id": current_trace},
        input={"category": category, "query_length": len(primary_query), "dual_route": use_dual},
    ) if client else nullcontext()

    with observation as span:
        start = perf_counter()
        degraded = None
        bm25_hits = 0
        vector_hits = 0
        evidence: list[Evidence] = []
        if primary_query or secondary_query:
            with Session(mysql_engine()) as session:
                primary_ev, p_deg, p_bm25, p_vec = _search_single(session, primary_query, category, target_date, config, deadline)
                degraded = p_deg
                bm25_hits = p_bm25
                vector_hits = p_vec
                if use_dual:
                    exp_ev, e_deg, e_bm25, e_vec = _search_single(session, secondary_query, category, target_date, config, deadline)
                    degraded = degraded or e_deg
                    bm25_hits = max(bm25_hits, e_bm25)
                    vector_hits = max(vector_hits, e_vec)
                    evidence = fuse_dual_route(primary_ev, exp_ev, limit=EVIDENCE_LIMIT)
                else:
                    evidence = primary_ev
        latency = round((perf_counter() - start) * 1000, 2)
        if degraded:
            LOGGER.warning("RAG degraded to BM25: reason=%s trace_id=%s latency_ms=%.2f", degraded, current_trace, latency)
        if span is not None:
            span.update(
                output={"evidence_ids": [item.chunk_id for item in evidence]},
                metadata={
                    "latency_ms": latency,
                    "degraded": degraded,
                    "bm25_hits": bm25_hits,
                    "vector_hits": vector_hits,
                    "fusion": "dual_rrf" if use_dual else "rrf",
                },
            )
        return SearchResult(evidence, current_trace, latency, degraded, bm25_hits, vector_hits)
