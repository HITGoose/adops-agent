"""Standalone 100k synthetic vector storage selection benchmark: pgvector vs Milvus 3.0.7.

NOTE: Uses 100,000 synthetic clustered 512-dim embeddings purely for storage/index selection
benchmarking (recall vs latency vs QPS under scalar filtering). Strictly separate from
the business policy corpus.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from uuid import uuid4

import httpx
import numpy as np
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

DIM = 512
NUM_VECTORS = 100_000
NUM_QUERIES = 200
TOP_K = 10
CONCURRENCY = 16
AS_OF = 20261208
OPEN_EFFECTIVE_TO = 99991231
CATEGORIES = [
    "education", "beauty", "retail", "medical",
    "food", "finance", "realestate", "general",
]


def percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, ceil(pct * len(sorted_vals)) - 1))
    return round(sorted_vals[idx], 2)


def generate_synthetic_dataset(n: int = NUM_VECTORS, n_queries: int = NUM_QUERIES, seed: int = 42):
    rng = np.random.default_rng(seed)
    n_clusters = 256
    centers = rng.standard_normal((n_clusters, DIM), dtype=np.float32)
    centers /= np.linalg.norm(centers, axis=1, keepdims=True)

    cluster_ids = rng.integers(0, n_clusters, size=n)
    # Normalize noise to unit L2 norm BEFORE mixing so 512-dim cluster geometry stays realistic
    # (intra-cluster cosine ~0.60-0.90, matching real bge-small-zh-v1.5 embeddings).
    noise = rng.standard_normal((n, DIM), dtype=np.float32)
    noise /= np.linalg.norm(noise, axis=1, keepdims=True)
    alpha = rng.uniform(0.35, 0.85, size=(n, 1)).astype(np.float32)
    vectors = centers[cluster_ids] + alpha * noise
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)

    cat_idx = rng.integers(0, len(CATEGORIES), size=n)
    categories = np.array([CATEGORIES[i] for i in cat_idx])

    # 60% active, 40% expired historical versions
    active_mask = rng.random(n) < 0.60
    effective_from = np.where(active_mask, 20260101, 20240101).astype(np.int64)
    effective_to = np.where(active_mask, OPEN_EFFECTIVE_TO, 20251231).astype(np.int64)
    # Within active, 20% are v3 (for ~1.5% high-selectivity single-category v3 test), 80% v2; expired are v1
    v3_mask = active_mask & (rng.random(n) < 0.20)
    versions = np.where(~active_mask, "v1", np.where(v3_mask, "v3", "v2"))

    q_clusters = rng.integers(0, n_clusters, size=n_queries)
    q_noise = rng.standard_normal((n_queries, DIM), dtype=np.float32)
    q_noise /= np.linalg.norm(q_noise, axis=1, keepdims=True)
    q_alpha = rng.uniform(0.30, 0.70, size=(n_queries, 1)).astype(np.float32)
    queries = centers[q_clusters] + q_alpha * q_noise
    queries /= np.linalg.norm(queries, axis=1, keepdims=True)

    return vectors, categories, effective_from, effective_to, versions, queries


def compute_ground_truth(vectors, categories, effective_from, effective_to, versions, queries):
    scenarios = {
        "active_60pct": (effective_from <= AS_OF) & (effective_to > AS_OF),
        "cat_active_7.5pct": (categories == "education") & (effective_from <= AS_OF) & (effective_to > AS_OF),
        "cat_v3_1.5pct": (categories == "education") & (effective_from <= AS_OF) & (effective_to > AS_OF) & (versions == "v3"),
    }
    truth = {}
    for name, mask in scenarios.items():
        eligible_idx = np.flatnonzero(mask)
        sub = vectors[eligible_idx]
        # Exact cosine similarity via matmul (vectors are L2-normalized)
        sims = queries @ sub.T
        top_local = np.argpartition(-sims, TOP_K, axis=1)[:, :TOP_K]
        ordered = []
        for q_i in range(len(queries)):
            cand = top_local[q_i]
            cand = cand[np.argsort(-sims[q_i, cand])]
            ordered.append([int(eligible_idx[c]) for c in cand])
        truth[name] = {
            "eligible_count": int(len(eligible_idx)),
            "selectivity": round(len(eligible_idx) / len(vectors), 4),
            "top_ids": ordered,
        }
    return truth


def eval_recall(returned_lists: list[list[int]], truth_lists: list[list[int]], k: int) -> float:
    hits = []
    for ret, gt in zip(returned_lists, truth_lists, strict=True):
        gt_set = set(gt[:k])
        hits.append(len(set(ret[:k]) & gt_set) / len(gt_set))
    return round(sum(hits) / len(hits), 4)


def run_pgvector_benchmark(vectors, categories, effective_from, effective_to, versions, queries, truth, *, keep_table: bool = False):
    table = "bench_pgvector_100k"
    url = URL.create(
        "postgresql+psycopg",
        username=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        host="pgvector",
        database=os.environ["POSTGRES_DB"],
    )
    engine = create_engine(url, pool_size=24, max_overflow=8, pool_pre_ping=True)
    print("[pgvector] Creating table and loading 100k vectors...", flush=True)
    t_load = time.perf_counter()
    with engine.begin() as conn:
        conn.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")
        conn.exec_driver_sql(f"""
            CREATE TABLE {table} (
                id INTEGER PRIMARY KEY,
                embedding VECTOR({DIM}) NOT NULL,
                category VARCHAR(64) NOT NULL,
                effective_from INTEGER NOT NULL,
                effective_to INTEGER NOT NULL,
                policy_version VARCHAR(32) NOT NULL
            )
        """)
    raw_conn = engine.raw_connection()
    try:
        with raw_conn.cursor() as cur:
            batch_size = 5000
            for start in range(0, len(vectors), batch_size):
                end = min(len(vectors), start + batch_size)
                with cur.copy(
                    f"COPY {table} (id, embedding, category, effective_from, effective_to, policy_version) FROM STDIN"
                ) as copy:
                    for i in range(start, end):
                        vec_str = "[" + ",".join(f"{x:.6f}" for x in vectors[i].tolist()) + "]"
                        copy.write_row((i, vec_str, str(categories[i]), int(effective_from[i]), int(effective_to[i]), str(versions[i])))
            raw_conn.commit()
    finally:
        raw_conn.close()
    insert_sec = round(time.perf_counter() - t_load, 2)
    print(f"[pgvector] Loaded 100k rows in {insert_sec}s. Building HNSW(m=16, ef_construction=64) + scalar indexes...", flush=True)

    t_idx = time.perf_counter()
    with engine.begin() as conn:
        conn.exec_driver_sql("SET maintenance_work_mem = '512MB'")
        conn.exec_driver_sql(f"CREATE INDEX ix_{table}_hnsw ON {table} USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)")
        conn.exec_driver_sql(f"CREATE INDEX ix_{table}_filter ON {table} (category, effective_from, effective_to, policy_version)")
        conn.exec_driver_sql(f"CREATE INDEX ix_{table}_dates ON {table} (effective_from, effective_to)")
        conn.exec_driver_sql(f"ANALYZE {table}")
    index_sec = round(time.perf_counter() - t_idx, 2)

    with engine.connect() as conn:
        total_mb = round(conn.scalar(text(f"SELECT pg_total_relation_size('{table}')")) / (1024 * 1024), 2)
        index_mb = round(conn.scalar(text(f"SELECT pg_indexes_size('{table}')")) / (1024 * 1024), 2)
    print(f"[pgvector] Index built in {index_sec}s, total={total_mb}MB, indexes={index_mb}MB", flush=True)

    scenario_sql = {
        "active_60pct": f"SELECT id FROM {table} WHERE effective_from <= {AS_OF} AND effective_to > {AS_OF} ORDER BY embedding <=> CAST(:q AS vector) LIMIT {TOP_K}",
        "cat_active_7.5pct": f"SELECT id FROM {table} WHERE category = 'education' AND effective_from <= {AS_OF} AND effective_to > {AS_OF} ORDER BY embedding <=> CAST(:q AS vector) LIMIT {TOP_K}",
        "cat_v3_1.5pct": f"SELECT id FROM {table} WHERE category = 'education' AND effective_from <= {AS_OF} AND effective_to > {AS_OF} AND policy_version = 'v3' ORDER BY embedding <=> CAST(:q AS vector) LIMIT {TOP_K}",
    }
    q_strs = ["[" + ",".join(f"{x:.6f}" for x in q.tolist()) + "]" for q in queries]

    configs = [
        ("hnsw_m16_efc64_ef40_iter", 40, "relaxed_order"),
        ("hnsw_m16_efc64_ef100_iter", 100, "relaxed_order"),
        ("hnsw_m16_efc64_ef40_noiter", 40, "off"),
    ]
    results = {}
    for cfg_name, ef_search, iter_mode in configs:
        cfg_out = {}
        for sc_name, sql in scenario_sql.items():
            if iter_mode == "off" and sc_name != "cat_v3_1.5pct":
                continue
            stmt = text(sql)
            # Warmup + capture planner strategy
            with engine.begin() as conn:
                conn.exec_driver_sql(f"SET LOCAL hnsw.ef_search = {ef_search}")
                conn.exec_driver_sql(f"SET LOCAL hnsw.iterative_scan = {iter_mode}")
                plan_lines = [r[0] for r in conn.execute(text("EXPLAIN " + sql), {"q": q_strs[0]}).fetchall()]
                plan_summary = " | ".join(line.strip() for line in plan_lines[:3])
                conn.execute(stmt, {"q": q_strs[0]}).fetchall()

            # Serial recall + latency
            serial_lats = []
            returned = []
            for qs in q_strs:
                t0 = time.perf_counter()
                with engine.begin() as conn:
                    conn.exec_driver_sql(f"SET LOCAL hnsw.ef_search = {ef_search}")
                    conn.exec_driver_sql(f"SET LOCAL hnsw.iterative_scan = {iter_mode}")
                    rows = conn.execute(stmt, {"q": qs}).fetchall()
                serial_lats.append((time.perf_counter() - t0) * 1000)
                returned.append([int(r[0]) for r in rows])

            serial_lats.sort()
            r5 = eval_recall(returned, truth[sc_name]["top_ids"], 5)
            r10 = eval_recall(returned, truth[sc_name]["top_ids"], 10)
            avg_returned = round(sum(len(r) for r in returned) / len(returned), 2)

            # 16-concurrency QPS
            def worker(idx: int) -> float:
                t0 = time.perf_counter()
                with engine.begin() as conn:
                    conn.exec_driver_sql(f"SET LOCAL hnsw.ef_search = {ef_search}")
                    conn.exec_driver_sql(f"SET LOCAL hnsw.iterative_scan = {iter_mode}")
                    conn.execute(stmt, {"q": q_strs[idx]}).fetchall()
                return (time.perf_counter() - t0) * 1000

            t_conc = time.perf_counter()
            with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
                conc_lats = sorted(pool.map(worker, range(len(q_strs))))
            conc_wall = time.perf_counter() - t_conc
            qps = round(len(q_strs) / conc_wall, 1)

            cfg_out[sc_name] = {
                "recall_at_5": r5,
                "recall_at_10": r10,
                "avg_returned": avg_returned,
                "serial_p50_ms": percentile(serial_lats, 0.50),
                "serial_p95_ms": percentile(serial_lats, 0.95),
                "serial_p99_ms": percentile(serial_lats, 0.99),
                "conc16_qps": qps,
                "conc16_p95_ms": percentile(conc_lats, 0.95),
                "plan": plan_summary,
            }
            print(f"[pgvector] {cfg_name} | {sc_name}: R@5={r5:.4f} R@10={r10:.4f} ret={avg_returned} p50={cfg_out[sc_name]['serial_p50_ms']}ms p95={cfg_out[sc_name]['serial_p95_ms']}ms qps16={qps} plan={plan_summary}", flush=True)
        results[cfg_name] = cfg_out

    if not keep_table:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")

    return {
        "engine": "pgvector 0.8.7 (PostgreSQL 17)",
        "insert_sec": insert_sec,
        "index_build_sec": index_sec,
        "total_size_mb": total_mb,
        "index_size_mb": index_mb,
        "configs": results,
    }


def milvus_post(client: httpx.Client, endpoint: str, payload: dict, timeout: float = 120.0):
    resp = client.post(f"/v2/vectordb/{endpoint}", json=payload, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Milvus {endpoint} failed: {data}")
    return data.get("data", {})


def run_milvus_collection_benchmark(
    uri: str,
    collection: str,
    hnsw_m: int,
    hnsw_efc: int,
    ef_list: list[int],
    vectors,
    categories,
    effective_from,
    effective_to,
    versions,
    queries,
    truth,
):
    limits = httpx.Limits(max_connections=32, max_keepalive_connections=32)
    client = httpx.Client(base_url=uri.rstrip("/"), timeout=120.0, limits=limits, trust_env=False)
    try:
        if milvus_post(client, "collections/has", {"collectionName": collection}).get("has"):
            milvus_post(client, "collections/drop", {"collectionName": collection})

        print(f"[milvus] Creating {collection} (M={hnsw_m}, efConstruction={hnsw_efc}, PartitionKey=category)...", flush=True)
        milvus_post(client, "collections/create", {
            "collectionName": collection,
            "schema": {
                "autoId": False,
                "enableDynamicField": False,
                "fields": [
                    {"fieldName": "id", "dataType": "Int64", "isPrimary": True},
                    {"fieldName": "embedding", "dataType": "FloatVector", "elementTypeParams": {"dim": str(DIM)}},
                    {"fieldName": "category", "dataType": "VarChar", "isPartitionKey": True, "elementTypeParams": {"max_length": "64"}},
                    {"fieldName": "effective_from", "dataType": "Int64"},
                    {"fieldName": "effective_to", "dataType": "Int64"},
                    {"fieldName": "policy_version", "dataType": "VarChar", "elementTypeParams": {"max_length": "32"}},
                ],
            },
            "params": {"consistencyLevel": "Bounded"},
        })

        t_ins = time.perf_counter()
        batch_size = 2000
        for start in range(0, len(vectors), batch_size):
            end = min(len(vectors), start + batch_size)
            rows = [
                {
                    "id": i,
                    "embedding": vectors[i].tolist(),
                    "category": str(categories[i]),
                    "effective_from": int(effective_from[i]),
                    "effective_to": int(effective_to[i]),
                    "policy_version": str(versions[i]),
                }
                for i in range(start, end)
            ]
            res = milvus_post(client, "entities/insert", {"collectionName": collection, "data": rows}, timeout=120.0)
            if res.get("insertCount") != len(rows):
                raise RuntimeError(f"Short insert: {res}")
        insert_sec = round(time.perf_counter() - t_ins, 2)
        print(f"[milvus] Inserted 100k rows in {insert_sec}s. Flushing segments, building HNSW + scalar indexes, and loading...", flush=True)

        t_idx = time.perf_counter()
        # Ensure all 100k inserted vectors are flushed into sealed segments before indexing.
        try:
            milvus_post(client, "collections/flush", {"collectionName": collection})
        except RuntimeError:
            pass
        milvus_post(client, "indexes/create", {
            "collectionName": collection,
            "indexParams": [
                {
                    "fieldName": "embedding",
                    "indexName": "embedding_hnsw_cosine",
                    "metricType": "COSINE",
                    "indexType": "HNSW",
                    "params": {"M": hnsw_m, "efConstruction": hnsw_efc},
                },
                {"fieldName": "effective_from", "indexName": "idx_effective_from", "indexType": "STL_SORT"},
                {"fieldName": "effective_to", "indexName": "idx_effective_to", "indexType": "STL_SORT"},
                {"fieldName": "policy_version", "indexName": "idx_policy_version", "indexType": "INVERTED"},
            ],
        })
        # Wait until HNSW index finishes indexing all 100,000 rows.
        for _ in range(300):
            desc = milvus_post(client, "indexes/describe", {
                "collectionName": collection,
                "indexName": "embedding_hnsw_cosine",
            })
            info = desc[0] if isinstance(desc, list) and desc else desc
            state = info.get("indexState") if isinstance(info, dict) else None
            indexed = int(info.get("indexedRows", 0)) if isinstance(info, dict) else 0
            pending = int(info.get("pendingIndexRows", 1)) if isinstance(info, dict) else 1
            if state == "Finished" and pending == 0 and indexed >= len(vectors):
                break
            time.sleep(0.5)
        milvus_post(client, "collections/load", {"collectionName": collection})
        for _ in range(120):
            load_state = milvus_post(client, "collections/get_load_state", {"collectionName": collection})
            if load_state.get("loadState") == "LoadStateLoaded":
                break
            time.sleep(0.5)
        count_res = milvus_post(client, "entities/query", {
            "collectionName": collection,
            "filter": "id >= 0",
            "outputFields": ["count(*)"],
            "consistencyLevel": "Strong",
        })
        visible_rows = int(count_res[0]["count(*)"]) if count_res else -1
        index_load_sec = round(time.perf_counter() - t_idx, 2)
        print(f"[milvus] {collection} flushed, indexed & loaded in {index_load_sec}s (visible_rows={visible_rows}, desc={info})", flush=True)
        if visible_rows != len(vectors):
            raise RuntimeError(f"Milvus visible rows mismatch: expected {len(vectors)}, got {visible_rows}")

        scenario_filters = {
            "active_60pct": f"effective_from <= {AS_OF} and effective_to > {AS_OF}",
            "cat_active_7.5pct": f'category == "education" and effective_from <= {AS_OF} and effective_to > {AS_OF}',
            "cat_v3_1.5pct": f'category == "education" and effective_from <= {AS_OF} and effective_to > {AS_OF} and policy_version == "v3"',
        }
        q_lists = [q.tolist() for q in queries]

        results = {}
        for ef in ef_list:
            cfg_name = f"hnsw_m{hnsw_m}_efc{hnsw_efc}_ef{ef}"
            cfg_out = {}
            for sc_name, expr in scenario_filters.items():
                # Warmup
                milvus_post(client, "entities/search", {
                    "collectionName": collection,
                    "data": [q_lists[0]],
                    "annsField": "embedding",
                    "limit": TOP_K,
                    "outputFields": ["id"],
                    "filter": expr,
                    "searchParams": {"metricType": "COSINE", "params": {"ef": ef}},
                    "consistencyLevel": "Bounded",
                })

                serial_lats = []
                returned = []
                for qv in q_lists:
                    t0 = time.perf_counter()
                    hits = milvus_post(client, "entities/search", {
                        "collectionName": collection,
                        "data": [qv],
                        "annsField": "embedding",
                        "limit": TOP_K,
                        "outputFields": ["id"],
                        "filter": expr,
                        "searchParams": {"metricType": "COSINE", "params": {"ef": ef}},
                        "consistencyLevel": "Bounded",
                    })
                    serial_lats.append((time.perf_counter() - t0) * 1000)
                    returned.append([int(h["id"]) for h in hits])

                serial_lats.sort()
                r5 = eval_recall(returned, truth[sc_name]["top_ids"], 5)
                r10 = eval_recall(returned, truth[sc_name]["top_ids"], 10)
                avg_returned = round(sum(len(r) for r in returned) / len(returned), 2)

                def worker(idx: int) -> float:
                    t0 = time.perf_counter()
                    milvus_post(client, "entities/search", {
                        "collectionName": collection,
                        "data": [q_lists[idx]],
                        "annsField": "embedding",
                        "limit": TOP_K,
                        "outputFields": ["id"],
                        "filter": expr,
                        "searchParams": {"metricType": "COSINE", "params": {"ef": ef}},
                        "consistencyLevel": "Bounded",
                    })
                    return (time.perf_counter() - t0) * 1000

                t_conc = time.perf_counter()
                with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
                    conc_lats = sorted(pool.map(worker, range(len(q_lists))))
                conc_wall = time.perf_counter() - t_conc
                qps = round(len(q_lists) / conc_wall, 1)

                cfg_out[sc_name] = {
                    "recall_at_5": r5,
                    "recall_at_10": r10,
                    "avg_returned": avg_returned,
                    "serial_p50_ms": percentile(serial_lats, 0.50),
                    "serial_p95_ms": percentile(serial_lats, 0.95),
                    "serial_p99_ms": percentile(serial_lats, 0.99),
                    "conc16_qps": qps,
                    "conc16_p95_ms": percentile(conc_lats, 0.95),
                }
                print(f"[milvus] {cfg_name} | {sc_name}: R@5={r5:.4f} R@10={r10:.4f} ret={avg_returned} p50={cfg_out[sc_name]['serial_p50_ms']}ms p95={cfg_out[sc_name]['serial_p95_ms']}ms qps16={qps}", flush=True)
            results[cfg_name] = cfg_out

        milvus_post(client, "collections/drop", {"collectionName": collection})
        return {
            "collection": collection,
            "hnsw_m": hnsw_m,
            "hnsw_ef_construction": hnsw_efc,
            "insert_sec": insert_sec,
            "index_and_load_sec": index_load_sec,
            "configs": results,
        }
    finally:
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="100k synthetic vector storage benchmark (pgvector vs Milvus)")
    parser.add_argument("--milvus-uri", default=os.getenv("MILVUS_URI", ""))
    parser.add_argument("--output", default="data/eval/vector-storage-benchmark-100k.json")
    args = parser.parse_args()

    print(f"Generating {NUM_VECTORS} synthetic 512-dim clustered vectors + {NUM_QUERIES} queries...", flush=True)
    vectors, categories, effective_from, effective_to, versions, queries = generate_synthetic_dataset()
    print("Computing exact brute-force ground truth over 3 scalar filter scenarios...", flush=True)
    truth = compute_ground_truth(vectors, categories, effective_from, effective_to, versions, queries)
    for k, v in truth.items():
        print(f"  scenario={k}: eligible={v['eligible_count']} ({v['selectivity']*100:.2f}%)", flush=True)

    report = {
        "dataset": {
            "type": "synthetic_clustered_gaussian_mixture",
            "note": "合成 10 万级向量存储选型压测集，与业务政策语料严格分离",
            "vectors": NUM_VECTORS,
            "dimensions": DIM,
            "clusters": 256,
            "queries": NUM_QUERIES,
            "concurrency": CONCURRENCY,
            "scenarios": {k: {"eligible_count": v["eligible_count"], "selectivity": v["selectivity"]} for k, v in truth.items()},
        },
        "pgvector": run_pgvector_benchmark(vectors, categories, effective_from, effective_to, versions, queries, truth),
    }

    if args.milvus_uri:
        m16 = run_milvus_collection_benchmark(
            args.milvus_uri, "bench_milvus_100k_m16", 16, 128, [64, 128],
            vectors, categories, effective_from, effective_to, versions, queries, truth,
        )
        m32 = run_milvus_collection_benchmark(
            args.milvus_uri, "bench_milvus_100k_m32", 32, 200, [128],
            vectors, categories, effective_from, effective_to, versions, queries, truth,
        )
        report["milvus"] = {
            "engine": "Milvus v3.0.7 (Standalone REST v2, Partition Key=category, STL_SORT+INVERTED scalar indexes)",
            "variants": [m16, m32],
        }

    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print(f"Benchmark JSON saved to {args.output}", flush=True)


if __name__ == "__main__":
    main()
