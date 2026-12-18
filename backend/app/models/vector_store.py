import os
import re
from datetime import date
from functools import lru_cache
from pathlib import Path

import httpx
from pgvector.sqlalchemy import VECTOR
from sqlalchemy import Column, Integer, MetaData, String, Table, Uuid, select, text
from sqlalchemy.dialects.postgresql import insert

from app.models.database import pgvector_engine

DIMENSIONS = 512
OPEN_EFFECTIVE_TO = 99991231
GENERAL_CATEGORY = "general"
CATEGORY_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
REQUIRED_MILVUS_FIELDS = {"id", "embedding", "category", "effective_from", "effective_to", "policy_version"}


def category_scope(category: str | None) -> list[str] | None:
    """Return effective category filter list: vertical queries also include cross-industry general laws."""
    if category is None:
        return None
    if category == GENERAL_CATEGORY:
        return [GENERAL_CATEGORY]
    return [category, GENERAL_CATEGORY]

policy_embedding = Table(
    "policy_embedding",
    MetaData(),
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("embedding", VECTOR(DIMENSIONS), nullable=False),
    Column("category", String(64), nullable=False),
    Column("effective_from", Integer, nullable=False),
    Column("effective_to", Integer, nullable=False),
    Column("policy_version", String(32), nullable=False),
)


def date_to_int(value: date | None, *, default: int = OPEN_EFFECTIVE_TO) -> int:
    if value is None:
        return default
    return value.year * 10000 + value.month * 100 + value.day


class PgvectorStore:
    def initialize(self, *, reset: bool = False) -> None:
        migration = Path(__file__).with_name("migrations") / "vector.sql"
        with pgvector_engine().begin() as connection:
            if reset:
                connection.exec_driver_sql("DROP TABLE IF EXISTS policy_embedding")
            for statement in migration.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    connection.exec_driver_sql(statement)

    def store(self, records: list[dict]) -> None:
        if not records:
            return
        statement = insert(policy_embedding).values(records)
        statement = statement.on_conflict_do_update(
            index_elements=["id"],
            set_={
                "embedding": statement.excluded.embedding,
                "category": statement.excluded.category,
                "effective_from": statement.excluded.effective_from,
                "effective_to": statement.excluded.effective_to,
                "policy_version": statement.excluded.policy_version,
            },
        )
        with pgvector_engine().begin() as connection:
            connection.execute(statement)

    def search(
        self,
        embedding: list[float],
        *,
        category: str | None = None,
        as_of: date | None = None,
        limit: int = 20,
    ) -> dict[str, float]:
        as_of_int = date_to_int(as_of or date.today())
        distance = policy_embedding.c.embedding.cosine_distance(embedding).label("distance")
        statement = select(policy_embedding.c.id, distance).where(
            policy_embedding.c.effective_from <= as_of_int,
            policy_embedding.c.effective_to > as_of_int,
        )
        cats = category_scope(category)
        if cats is not None:
            if len(cats) == 1:
                statement = statement.where(policy_embedding.c.category == cats[0])
            else:
                statement = statement.where(policy_embedding.c.category.in_(cats))
        statement = statement.order_by(distance).limit(limit)
        with pgvector_engine().begin() as connection:
            connection.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
            return {row_id: 1.0 - float(value) for row_id, value in connection.execute(statement)}


class MilvusStore:
    def __init__(self, uri: str, token: str, collection: str) -> None:
        self.collection = collection
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.client = httpx.Client(base_url=uri.rstrip("/"), headers=headers, timeout=30, trust_env=False)

    def request(self, endpoint: str, payload: dict, *, timeout: float = 30) -> dict | list:
        response = self.client.post(f"/v2/vectordb/{endpoint}", json={
            "collectionName": self.collection, **payload,
        }, timeout=timeout)
        response.raise_for_status()
        result = response.json()
        if result.get("code") != 0:
            raise RuntimeError(f"Milvus {endpoint} failed (code {result.get('code')}): {result.get('message', '')}")
        return result.get("data", {})

    def _has_required_schema(self) -> bool:
        desc = self.request("collections/describe", {})
        fields = {field.get("name") for field in desc.get("fields", [])}
        return REQUIRED_MILVUS_FIELDS <= fields

    def initialize(self, *, reset: bool = False) -> None:
        exists = bool(self.request("collections/has", {}).get("has"))
        if exists and (reset or not self._has_required_schema()):
            self.request("collections/drop", {})
            exists = False
        if not exists:
            self.request("collections/create", {
                "schema": {
                    "autoId": False,
                    "enableDynamicField": False,
                    "fields": [
                        {"fieldName": "id", "dataType": "VarChar", "isPrimary": True,
                         "elementTypeParams": {"max_length": "36"}},
                        {"fieldName": "embedding", "dataType": "FloatVector",
                         "elementTypeParams": {"dim": str(DIMENSIONS)}},
                        {"fieldName": "category", "dataType": "VarChar", "isPartitionKey": True,
                         "elementTypeParams": {"max_length": "64"}},
                        {"fieldName": "effective_from", "dataType": "Int64"},
                        {"fieldName": "effective_to", "dataType": "Int64"},
                        {"fieldName": "policy_version", "dataType": "VarChar",
                         "elementTypeParams": {"max_length": "32"}},
                    ],
                },
                "indexParams": [
                    {
                        "fieldName": "embedding",
                        "indexName": "embedding_hnsw_cosine",
                        "metricType": "COSINE",
                        "indexType": "HNSW",
                        "params": {"M": 16, "efConstruction": 128},
                    },
                    {
                        "fieldName": "effective_from",
                        "indexName": "idx_effective_from",
                        "indexType": "STL_SORT",
                    },
                    {
                        "fieldName": "effective_to",
                        "indexName": "idx_effective_to",
                        "indexType": "STL_SORT",
                    },
                    {
                        "fieldName": "policy_version",
                        "indexName": "idx_policy_version",
                        "indexType": "INVERTED",
                    },
                ],
                "params": {"consistencyLevel": "Strong"},
            })
        self.request("collections/load", {})

    def store(self, records: list[dict]) -> None:
        if not records:
            return
        result = self.request("entities/upsert", {"data": records})
        if result.get("upsertCount") != len(records):
            raise RuntimeError("Milvus did not acknowledge all policy vectors")

    def search(
        self,
        embedding: list[float],
        *,
        category: str | None = None,
        as_of: date | None = None,
        limit: int = 20,
    ) -> dict[str, float]:
        as_of_int = date_to_int(as_of or date.today())
        clauses = [f"effective_from <= {as_of_int}", f"effective_to > {as_of_int}"]
        cats = category_scope(category)
        if cats is not None:
            for cat in cats:
                if not CATEGORY_PATTERN.fullmatch(cat):
                    raise ValueError(f"Invalid category filter: {cat!r}")
            if len(cats) == 1:
                clauses.insert(0, f'category == "{cats[0]}"')
            else:
                quoted = ", ".join(f'"{cat}"' for cat in cats)
                clauses.insert(0, f"category in [{quoted}]")
        expr = " and ".join(clauses)
        matches = self.request("entities/search", {
            "data": [embedding],
            "annsField": "embedding",
            "outputFields": ["id"],
            "limit": limit,
            "filter": expr,
            "searchParams": {"metricType": "COSINE", "params": {"ef": max(64, limit * 4)}},
            "consistencyLevel": "Strong",
        }, timeout=1)
        return {row["id"]: float(row["distance"]) for row in matches}


@lru_cache
def vector_store() -> PgvectorStore | MilvusStore:
    match os.environ.get("VECTOR_BACKEND", "pgvector"):
        case "pgvector":
            return PgvectorStore()
        case "milvus":
            uri = os.environ.get("MILVUS_URI")
            if not uri:
                raise RuntimeError("MILVUS_URI is required for VECTOR_BACKEND=milvus")
            return MilvusStore(uri, os.environ.get("MILVUS_TOKEN", ""), os.environ.get("MILVUS_COLLECTION", "adops_policy_embedding"))
        case _:
            raise ValueError("VECTOR_BACKEND must be pgvector or milvus")
