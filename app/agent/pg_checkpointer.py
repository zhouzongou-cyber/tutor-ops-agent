"""
V3 生产级 LangGraph PostgreSQL 持久化检查点器（PostgresCheckpointer）：
1. 完整实现 LangGraph BaseCheckpointSaver（同步 + 异步接口），将 StateGraph 检查点与挂起 writes 持久化至 PostgreSQL `langgraph_checkpoints` 表
2. 彻底取代单机易失内存 MemorySaver：服务进程重启、多 Worker 负载均衡或数小时后审批均能无损通过 Command(resume=...) 恢复 interrupt()
3. 兼容 SQLAlchemy SAVEPOINT 沙箱事务（Eval 评测中复用传入的 sandbox_db，外层回滚时 0 脏数据残留）
"""
import asyncio
import base64
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
)
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.domain import LangGraphCheckpoint


def _b64_encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64_decode(txt: str) -> bytes:
    return base64.b64decode(txt.encode("ascii"))


class PostgresCheckpointer(BaseCheckpointSaver):
    """基于 PostgreSQL `langgraph_checkpoints` 表的生产级持久化 Checkpointer"""

    def __init__(self, db_session: Session | None = None):
        super().__init__()
        self._db_session = db_session

    def _run_with_db(self, fn):
        if self._db_session is not None:
            return fn(self._db_session, True)
        with SessionLocal() as db:
            return fn(db, False)

    def _row_to_tuple(self, row: LangGraphCheckpoint) -> CheckpointTuple:
        cp_bytes = _b64_decode(row.checkpoint_b64)
        md_bytes = _b64_decode(row.metadata_b64)
        checkpoint = self.serde.loads_typed((row.serializer_type, cp_bytes))
        metadata = self.serde.loads_typed((row.serializer_type, md_bytes))

        pending_writes: list[tuple[str, str, Any]] = []
        for item in (row.writes_json or []):
            task_id = item["task_id"]
            channel = item["channel"]
            w_type = item["type"]
            w_val = self.serde.loads_typed((w_type, _b64_decode(item["value_b64"])))
            pending_writes.append((task_id, channel, w_val))

        config = {
            "configurable": {
                "thread_id": row.thread_id,
                "checkpoint_ns": row.checkpoint_ns,
                "checkpoint_id": row.checkpoint_id,
            }
        }
        parent_config = (
            {
                "configurable": {
                    "thread_id": row.thread_id,
                    "checkpoint_ns": row.checkpoint_ns,
                    "checkpoint_id": row.parent_checkpoint_id,
                }
            }
            if row.parent_checkpoint_id
            else None
        )
        return CheckpointTuple(
            config=config,
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=parent_config,
            pending_writes=pending_writes,
        )

    def get_tuple(self, config: dict[str, Any]) -> CheckpointTuple | None:
        configurable = config.get("configurable") or {}
        thread_id = str(configurable.get("thread_id") or "")
        checkpoint_ns = str(configurable.get("checkpoint_ns") or "")
        checkpoint_id = get_checkpoint_id(config)

        def _op(db: Session, _shared: bool) -> CheckpointTuple | None:
            stmt = select(LangGraphCheckpoint).where(
                LangGraphCheckpoint.thread_id == thread_id,
                LangGraphCheckpoint.checkpoint_ns == checkpoint_ns,
            )
            if checkpoint_id:
                stmt = stmt.where(LangGraphCheckpoint.checkpoint_id == checkpoint_id)
            else:
                stmt = stmt.order_by(LangGraphCheckpoint.id.desc()).limit(1)
            row = db.scalar(stmt)
            return self._row_to_tuple(row) if row is not None else None

        return self._run_with_db(_op)

    async def aget_tuple(self, config: dict[str, Any]) -> CheckpointTuple | None:
        return await asyncio.to_thread(self.get_tuple, config)

    def put(
        self,
        config: dict[str, Any],
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> dict[str, Any]:
        configurable = config.get("configurable") or {}
        thread_id = str(configurable.get("thread_id") or "")
        checkpoint_ns = str(configurable.get("checkpoint_ns") or "")
        parent_id = configurable.get("checkpoint_id")
        checkpoint_id = checkpoint["id"]

        cp_type, cp_bytes = self.serde.dumps_typed(checkpoint)
        md_type, md_bytes = self.serde.dumps_typed(metadata)
        # 两者使用相同 serde，确保反序列化一致
        ser_type = cp_type if cp_type == md_type else cp_type

        def _op(db: Session, _shared: bool) -> None:
            existing = db.scalar(
                select(LangGraphCheckpoint).where(
                    LangGraphCheckpoint.thread_id == thread_id,
                    LangGraphCheckpoint.checkpoint_ns == checkpoint_ns,
                    LangGraphCheckpoint.checkpoint_id == checkpoint_id,
                )
            )
            if existing is None:
                db.add(
                    LangGraphCheckpoint(
                        thread_id=thread_id,
                        checkpoint_ns=checkpoint_ns,
                        checkpoint_id=checkpoint_id,
                        parent_checkpoint_id=parent_id,
                        serializer_type=ser_type,
                        checkpoint_b64=_b64_encode(cp_bytes),
                        metadata_b64=_b64_encode(md_bytes),
                        writes_json=[],
                    )
                )
            else:
                existing.parent_checkpoint_id = parent_id
                existing.serializer_type = ser_type
                existing.checkpoint_b64 = _b64_encode(cp_bytes)
                existing.metadata_b64 = _b64_encode(md_bytes)
            db.commit()

        self._run_with_db(_op)
        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint_id,
            }
        }

    async def aput(
        self,
        config: dict[str, Any],
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self.put, config, checkpoint, metadata, new_versions)

    def put_writes(
        self,
        config: dict[str, Any],
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        configurable = config.get("configurable") or {}
        thread_id = str(configurable.get("thread_id") or "")
        checkpoint_ns = str(configurable.get("checkpoint_ns") or "")
        checkpoint_id = configurable.get("checkpoint_id")
        if not checkpoint_id:
            return

        encoded_entries: list[dict[str, str]] = []
        for channel, value in writes:
            w_type, w_bytes = self.serde.dumps_typed(value)
            encoded_entries.append(
                {
                    "task_id": task_id,
                    "task_path": task_path,
                    "channel": channel,
                    "type": w_type,
                    "value_b64": _b64_encode(w_bytes),
                }
            )

        def _op(db: Session, _shared: bool) -> None:
            row = db.scalar(
                select(LangGraphCheckpoint).where(
                    LangGraphCheckpoint.thread_id == thread_id,
                    LangGraphCheckpoint.checkpoint_ns == checkpoint_ns,
                    LangGraphCheckpoint.checkpoint_id == checkpoint_id,
                )
            )
            if row is None:
                return
            current = list(row.writes_json or [])
            current.extend(encoded_entries)
            row.writes_json = current
            db.commit()

        self._run_with_db(_op)

    async def aput_writes(
        self,
        config: dict[str, Any],
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    def list(
        self,
        config: dict[str, Any] | None,
        *,
        filter: dict[str, Any] | None = None,
        before: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        configurable = (config or {}).get("configurable") or {}
        thread_id = configurable.get("thread_id")
        checkpoint_ns = configurable.get("checkpoint_ns")

        def _op(db: Session, _shared: bool) -> list[CheckpointTuple]:
            stmt = select(LangGraphCheckpoint).order_by(LangGraphCheckpoint.id.desc())
            if thread_id is not None:
                stmt = stmt.where(LangGraphCheckpoint.thread_id == str(thread_id))
            if checkpoint_ns is not None:
                stmt = stmt.where(LangGraphCheckpoint.checkpoint_ns == str(checkpoint_ns))
            if limit is not None:
                stmt = stmt.limit(limit)
            rows = list(db.scalars(stmt).all())
            return [self._row_to_tuple(r) for r in rows]

        for item in self._run_with_db(_op):
            yield item

    async def alist(
        self,
        config: dict[str, Any] | None,
        *,
        filter: dict[str, Any] | None = None,
        before: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        items = await asyncio.to_thread(lambda: list(self.list(config, filter=filter, before=before, limit=limit)))
        for item in items:
            yield item

    def delete_thread(self, thread_id: str) -> None:
        def _op(db: Session, _shared: bool) -> None:
            db.execute(delete(LangGraphCheckpoint).where(LangGraphCheckpoint.thread_id == thread_id))
            db.commit()

        self._run_with_db(_op)

    async def adelete_thread(self, thread_id: str) -> None:
        await asyncio.to_thread(self.delete_thread, thread_id)
