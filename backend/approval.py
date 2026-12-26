from threading import Lock
from typing import TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple, WRITES_IDX_MAP
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import select

from .db import WorkflowCheckpoint, WorkflowWrite


class TransactionCheckpointSaver(BaseCheckpointSaver):
    """Persist root checkpoints in the same database transaction as the civic action."""

    def __init__(self, db):
        super().__init__()
        self.db = db
        self.lock = Lock()

    def encode(self, value):
        kind, data = self.serde.dumps_typed(value)
        return kind.encode() + b"\0" + data

    def decode(self, blob):
        kind, data = blob.split(b"\0", 1)
        return self.serde.loads_typed((kind.decode(), data))

    @staticmethod
    def config(thread, checkpoint=None):
        values = {"thread_id": thread, "checkpoint_ns": ""}
        if checkpoint:
            values["checkpoint_id"] = checkpoint
        return {"configurable": values}

    def get_tuple(self, config):
        values = config["configurable"]
        thread, key = values["thread_id"], values.get("checkpoint_id")
        with self.lock:
            query = select(WorkflowCheckpoint).where(WorkflowCheckpoint.thread_id == thread)
            if key:
                query = query.where(WorkflowCheckpoint.id == key)
            row = self.db.scalar(query.order_by(WorkflowCheckpoint.id.desc()).limit(1))
            if not row:
                return None
            writes = self.db.scalars(select(WorkflowWrite).where(
                WorkflowWrite.thread_id == thread, WorkflowWrite.checkpoint_id == row.id
            ).order_by(WorkflowWrite.path, WorkflowWrite.task_id, WorkflowWrite.index))
            return CheckpointTuple(
                config=self.config(thread, row.id), checkpoint=self.decode(row.payload),
                metadata=self.decode(row.metadata_payload),
                parent_config=self.config(thread, row.parent_id) if row.parent_id else None,
                pending_writes=[(write.task_id, write.channel, self.decode(write.payload)) for write in writes],
            )

    def put(self, config, checkpoint, metadata, new_versions):
        values = config["configurable"]
        thread, key = values["thread_id"], checkpoint["id"]
        with self.lock:
            self.db.merge(WorkflowCheckpoint(thread_id=thread, id=key, parent_id=values.get("checkpoint_id"),
                                             payload=self.encode(checkpoint), metadata_payload=self.encode(metadata)))
            self.db.flush()
        return self.config(thread, key)

    def put_writes(self, config, writes, task_id, task_path=""):
        values = config["configurable"]
        thread, checkpoint_id = values["thread_id"], values["checkpoint_id"]
        with self.lock:
            for index, (channel, value) in enumerate(writes):
                index = WRITES_IDX_MAP.get(channel, index)
                key = (thread, checkpoint_id, task_id, index)
                row = self.db.get(WorkflowWrite, key)
                if row is not None and index >= 0:
                    continue
                self.db.merge(WorkflowWrite(thread_id=thread, checkpoint_id=checkpoint_id, task_id=task_id, index=index,
                                            path=task_path, channel=channel, payload=self.encode(value)))
            self.db.flush()


class ApprovalState(TypedDict, total=False):
    kind: str
    resource: str
    decision: str


def wait_for_review(state):
    choice = interrupt({"kind": state["kind"], "resource": state["resource"]})
    expected = {"submit"} if state["kind"] == "intake" else {"confirm", "dispute"}
    if choice not in expected:
        raise ValueError("Unsupported approval decision")
    return {"decision": choice}


def graph(db):
    model = StateGraph(ApprovalState)
    model.add_node("human_review", wait_for_review)
    model.add_edge(START, "human_review")
    model.add_edge("human_review", END)
    return model.compile(checkpointer=TransactionCheckpointSaver(db))


def start(db, kind, resource):
    review = graph(db)
    config = TransactionCheckpointSaver.config(f"{kind}:{resource}")
    if not review.get_state(config).values:
        review.invoke({"kind": kind, "resource": resource}, config=config)
    return review, config


def resume(db, kind, resource, choice):
    review, config = start(db, kind, resource)
    state = review.get_state(config)
    if not state.values.get("decision"):
        review.invoke(Command(resume=choice), config=config)
        state = review.get_state(config)
    if state.values.get("decision") != choice:
        raise ValueError("Conflicting human review decision")
