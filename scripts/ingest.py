import argparse
import hashlib
import json
import re
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from unicodedata import normalize
from uuid import NAMESPACE_URL, uuid5

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import inspect, select, text, update
from sqlalchemy.orm import Session

from app.models import schema
from app.models.database import mysql_engine
from app.models.policy_index import VectorRecord, terms, write_vectors
from app.models.schema import Policy, PolicyChunk, PolicyChunkTerm, RiskLevel
from app.models.vector_store import vector_store

POLICY_ROOT = Path(__file__).resolve().parent.parent / "data" / "policies"
MIGRATIONS = Path(schema.__file__).with_name("migrations")
HEADING = re.compile(r"^(#{1,3})[ \t]+([^\n]+)$", re.MULTILINE)
CLAUSE_HEADING = re.compile(r"([A-Z0-9-]+)\s+\[([低中高])\]\s+(.+)")


class Metadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy_code: str = Field(pattern=r"^[A-Z][A-Z0-9-]{2,63}$")
    version: str = Field(pattern=r"^v[1-9][0-9]{0,9}$")
    category: str = Field(pattern=r"^[a-z][a-z0-9-]{1,63}$")
    effective_from: date
    risk_level: RiskLevel


@dataclass(frozen=True)
class Clause:
    number: str
    heading_path: list[str]
    risk: RiskLevel
    start: int
    end: int
    content: str


@dataclass(frozen=True)
class Document:
    metadata: Metadata
    path: str
    source: str
    title: str
    digest: str
    clauses: list[Clause]


def parse(path: Path, *, policy_root: Path = POLICY_ROOT) -> Document:
    relative = path.resolve().relative_to(policy_root.resolve())
    source = path.read_text(encoding="utf-8")
    first = source.partition("\n")[0]
    if not first.startswith("<!-- ") or not first.endswith(" -->"):
        raise ValueError(f"{relative}: missing policy metadata")
    metadata = Metadata.model_validate_json(first[5:-4])
    if relative.parts[0] != metadata.category:
        raise ValueError(f"{relative}: category and source directory differ")

    headings = list(HEADING.finditer(source))
    title, section = "", ""
    clauses = []
    numbers = set()
    normalized_texts = set()
    for index, heading in enumerate(headings):
        level, label = heading.groups()
        match level:
            case "#":
                if title:
                    raise ValueError(f"{relative}: only one policy title is allowed")
                title = label
                section = ""
            case "##":
                section = label
            case "###":
                clause = CLAUSE_HEADING.fullmatch(label)
                if not (clause and title and section):
                    raise ValueError(f"{relative}: invalid clause heading {label}")
                number, risk, clause_title = clause.groups()
                if len(number) > 64 or number in numbers:
                    raise ValueError(f"{relative}: invalid or duplicate clause number {number}")
                numbers.add(number)

                boundary = headings[index + 1].start() if index + 1 < len(headings) else len(source)
                span = source[heading.end():boundary]
                content = span.strip()
                if not content:
                    raise ValueError(f"{relative}: empty clause {number}")
                canonical = " ".join(normalize("NFKC", content).split())
                if canonical in normalized_texts:
                    continue
                normalized_texts.add(canonical)
                start = heading.end() + len(span) - len(span.lstrip())
                clauses.append(Clause(number, [title, section, clause_title], RiskLevel(risk), start, start + len(content), content))

    if not clauses:
        raise ValueError(f"{relative}: no clauses")
    return Document(metadata, relative.as_posix(), source, title, hashlib.sha256(source.encode()).hexdigest(), clauses)


def migration_config() -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    return config


@contextmanager
def publication_lock():
    with mysql_engine().connect() as connection:
        if connection.scalar(text("SELECT GET_LOCK('adops_policy_ingest', 30)")) != 1:
            raise RuntimeError("A migration or policy publication is already in progress")
        connection.commit()
        try:
            yield connection
        finally:
            connection.execute(text("SELECT RELEASE_LOCK('adops_policy_ingest')"))


def migrate() -> None:
    with publication_lock():
        vector_store().initialize()
        command.upgrade(migration_config(), "head")


def indexed_text(code: str, number: str, heading_path: list[str], content: str) -> str:
    return "\n".join([code, number, *heading_path, content])


def publish(session: Session, document: Document) -> dict:
    meta = document.metadata
    base_query = select(Policy).where(Policy.policy_code == meta.policy_code)
    registered = session.scalar(base_query.where(Policy.version == meta.version))
    if registered is not None:
        if registered.source_digest != document.digest:
            raise ValueError(f"{meta.policy_code}/{meta.version}: frozen source differs")
        return {"policy_code": meta.policy_code, "version": meta.version, "outcome": "unchanged", "chunks": 0}

    previous = session.scalar(base_query.order_by(Policy.effective_from.desc()).limit(1))
    vector_items: list[VectorRecord] = []
    if previous is not None:
        if meta.effective_from <= previous.effective_from or int(meta.version[1:]) <= int(previous.version[1:]):
            raise ValueError(f"{meta.policy_code}/{meta.version}: dates and versions must advance")
        previous.effective_to = meta.effective_from
        session.execute(
            update(PolicyChunk).where(PolicyChunk.policy_id == previous.id).values(effective_to=meta.effective_from)
        )
        prev_chunks = session.scalars(select(PolicyChunk).where(PolicyChunk.policy_id == previous.id)).all()
        for prev_chunk in prev_chunks:
            vector_items.append(VectorRecord(
                embedding_id=prev_chunk.embedding_id,
                text=indexed_text(previous.policy_code, prev_chunk.clause_no, prev_chunk.heading_path, prev_chunk.content),
                category=previous.category,
                effective_from=prev_chunk.effective_from,
                effective_to=meta.effective_from,
                policy_version=previous.version,
            ))

    policy = Policy(
        **meta.model_dump(), title=document.title, source_path=document.path,
        source_text=document.source, source_digest=document.digest,
    )
    session.add(policy)
    session.flush()
    postings = []
    for clause in document.clauses:
        source = indexed_text(meta.policy_code, clause.number, clause.heading_path, clause.content)
        counts = Counter(terms(source))
        embedding_id = str(uuid5(NAMESPACE_URL, f"adops:{document.digest}:{clause.number}"))
        chunk = PolicyChunk(
            policy_id=policy.id, clause_no=clause.number, heading_path=clause.heading_path,
            category=meta.category, risk_level=clause.risk, effective_from=meta.effective_from,
            start_offset=clause.start, end_offset=clause.end, content=clause.content,
            token_count=counts.total(), embedding_id=embedding_id,
        )
        session.add(chunk)
        postings.append((chunk, counts))
        vector_items.append(VectorRecord(
            embedding_id=embedding_id,
            text=source,
            category=meta.category,
            effective_from=meta.effective_from,
            effective_to=None,
            policy_version=meta.version,
        ))

    session.flush()
    for chunk, counts in postings:
        session.add_all(PolicyChunkTerm(term=term, chunk_id=chunk.id, frequency=count) for term, count in counts.items())
    session.flush()
    # The SQL version is still invisible. A retry can reuse vectors committed by an interrupted publication.
    write_vectors(vector_items)
    return {"policy_code": meta.policy_code, "version": meta.version, "outcome": "frozen", "chunks": len(document.clauses)}


def correct_food_effective_date(session: Session, document: Document) -> None:
    """Narrow erratum. Preserve all chunk IDs and reject any other frozen-source edit."""
    meta = document.metadata
    if (meta.policy_code, meta.version, meta.effective_from) != ("SAMR-FOODLBL", "v2025", date(2027, 3, 16)):
        raise ValueError("Expected the dated food label regulation")
    row = session.scalar(select(Policy).where(Policy.policy_code == meta.policy_code,
                          Policy.version == meta.version).with_for_update())
    if row is None or row.source_digest == document.digest:
        return
    original = document.source.replace('"effective_from":"2027-03-16"', '"effective_from":"2025-03-14"', 1)
    if row.source_text != original or row.source_digest != hashlib.sha256(original.encode()).hexdigest():
        raise ValueError("Unexpected previous version")
    chunks = session.scalars(select(PolicyChunk).where(PolicyChunk.policy_id == row.id)).all()
    if len(chunks) != 54 or any(document.source[c.start_offset:c.end_offset] != c.content for c in chunks):
        raise ValueError("Clause text changed")
    row.effective_from, row.source_text, row.source_digest = meta.effective_from, document.source, document.digest
    for c in chunks:
        c.effective_from = meta.effective_from
    session.flush()
    write_vectors([VectorRecord(c.embedding_id, indexed_text(row.policy_code, c.clause_no, c.heading_path, c.content),
                                c.category, c.effective_from, c.effective_to, row.version) for c in chunks])


def ingest(documents: list[Document], *, correct_food_date: bool = False) -> None:
    with publication_lock() as connection:
        revision = None
        if inspect(connection).has_table("alembic_version"):
            revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
        expected = ScriptDirectory.from_config(migration_config()).get_current_head()
        if revision != expected:
            raise RuntimeError("Run scripts.ingest --migrate-only with the database migration account first")
        connection.commit()
        with Session(connection) as session:
            for document in documents:
                with session.begin():
                    if correct_food_date and document.metadata.policy_code == "SAMR-FOODLBL":
                        correct_food_effective_date(session, document)
                    result = publish(session, document)
                print(json.dumps(result, ensure_ascii=False), flush=True)


def reindex_vectors() -> None:
    with publication_lock() as connection:
        vector_store().initialize()
        query = select(
            PolicyChunk.embedding_id,
            Policy.policy_code,
            PolicyChunk.clause_no,
            PolicyChunk.heading_path,
            PolicyChunk.content,
            Policy.category,
            PolicyChunk.effective_from,
            PolicyChunk.effective_to,
            Policy.version,
        ).join(
            Policy, Policy.id == PolicyChunk.policy_id,
        ).order_by(PolicyChunk.id)
        count = 0
        with connection.execution_options(yield_per=64).execute(query) as result:
            for batch in result.partitions():
                items = [
                    VectorRecord(
                        embedding_id=embedding_id,
                        text=indexed_text(code, number, headings, content),
                        category=category,
                        effective_from=effective_from,
                        effective_to=effective_to,
                        policy_version=version,
                    )
                    for embedding_id, code, number, headings, content, category, effective_from, effective_to, version in batch
                ]
                write_vectors(items)
                count += len(items)
        print(json.dumps({"vectors_indexed": count}), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="入库并冻结广告合规政策条款")
    parser.add_argument("--policy-root", type=Path, default=POLICY_ROOT, help="政策目录路径（默认 data/policies）")
    parser.add_argument("--correct-food-date", action="store_true", help="Apply only the verified SAMR-FOODLBL date erratum")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--publish", type=Path, help="相对政策目录的单个版本文件")
    mode.add_argument("--migrate-only", action="store_true", help="运行迁移，需要有创建审计触发器权限的 MySQL 账户")
    mode.add_argument("--reindex-vectors", action="store_true", help="从已冻结条款重建当前后端的向量")
    args = parser.parse_args()
    if args.migrate_only:
        migrate()
        print("MySQL migrations and vector store initialization applied", flush=True)
        return
    if args.reindex_vectors:
        reindex_vectors()
        return
    policy_root = args.policy_root.resolve()
    paths = [policy_root / args.publish] if args.publish else sorted(policy_root.glob("*/*.md"))
    if not paths:
        parser.error(f"找不到政策文件: {policy_root}")
    documents = [parse(path, policy_root=policy_root) for path in paths]
    ingest(sorted(documents, key=lambda doc: (doc.metadata.policy_code, doc.metadata.effective_from)), correct_food_date=args.correct_food_date)


if __name__ == "__main__":
    main()
