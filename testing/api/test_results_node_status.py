import asyncio
import json
import uuid

import jsonpatch
import pytest

from api.server.db.mongo import mongo
from api.server.db.workflowresults import WorkflowStatus, UpdateMessage
from api.server.endpoints import results
from api.server.endpoints.results import apply_node_patches
from common import async_mongo_helpers as mongo_helpers
from common.config import static


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def node_patch(op, node_id, execution_id, status, **extra):
    value = {"name": "echo", "node_id": node_id, "label": "echo 1", "app_name": "basics",
             "execution_id": execution_id, "combined_id": f"{node_id}:{execution_id}", "parameters": {},
             "status": status, "started_at": "2020-01-01 00:00:00", **extra}
    return [{"op": op, "path": f"/node_statuses/{node_id}", "value": value}]


created_executions = []


@pytest.fixture(autouse=True)
def remove_created_executions():
    yield
    run(mongo.async_client.walkoff_db.workflowqueue.delete_many({"execution_id": {"$in": created_executions}}))
    created_executions.clear()


async def create_status(col):
    execution_id = uuid.uuid4()
    created_executions.append(execution_id)
    status = WorkflowStatus(name="wf", status="EXECUTING", execution_id=execution_id, workflow_id=uuid.uuid4(),
                            user="admin", node_statuses={})
    await mongo_helpers.create_item(col, WorkflowStatus, status, id_key="execution_id")
    return execution_id


async def apply_generic(col, message):
    old = await mongo_helpers.get_item(col, WorkflowStatus, message.execution_id, id_key="execution_id")
    new = WorkflowStatus(**jsonpatch.JsonPatch.from_string(message.message).apply(old.dict()))
    return await mongo_helpers.update_item(col, WorkflowStatus, message.execution_id, new, id_key="execution_id")


def update_message(execution_id, patches):
    return UpdateMessage(execution_id=execution_id, workflow_id=uuid.uuid4(), message=json.dumps(patches), type="node")


def test_node_patches_match_generic_path():
    col = mongo.async_client.walkoff_db.workflowqueue
    fast_id, generic_id = run(create_status(col)), run(create_status(col))
    node_id = str(uuid.uuid4())

    for op, status, extra in (("add", "EXECUTING", {}),
                              ("replace", "SUCCESS", {"result": {"out": [1, "two"]},
                                                      "completed_at": "2020-01-01 00:00:01"})):
        fast = run(apply_node_patches(col, update_message(fast_id, node_patch(op, node_id, str(fast_id), status, **extra))))
        generic = run(apply_generic(col, update_message(generic_id, node_patch(op, node_id, str(generic_id), status, **extra))))

        fast_node = json.loads(fast[node_id].json())
        generic_node = json.loads(generic.node_statuses[node_id].json())
        for node in (fast_node, generic_node):
            node.pop("execution_id"), node.pop("combined_id")
        assert fast_node == generic_node

    fast_doc = run(col.find_one({"execution_id": fast_id}, projection={"_id": False}))
    generic_doc = run(col.find_one({"execution_id": generic_id}, projection={"_id": False}))
    for doc, execution_id in ((fast_doc, fast_id), (generic_doc, generic_id)):
        assert doc.pop("execution_id") == execution_id
        doc.pop("workflow_id")
        node = doc["node_statuses"][node_id]
        assert node.pop("execution_id") == execution_id
        node.pop("combined_id")
    assert fast_doc == generic_doc


def test_replace_of_unknown_node_falls_back():
    col = mongo.async_client.walkoff_db.workflowqueue
    execution_id = run(create_status(col))
    node_id = str(uuid.uuid4())
    message = update_message(execution_id, node_patch("replace", node_id, str(execution_id), "SUCCESS"))
    assert run(apply_node_patches(col, message)) is None
    assert run(col.find_one({"execution_id": execution_id}))["node_statuses"] == {}


def test_unknown_execution_and_workflow_patches_fall_back():
    col = mongo.async_client.walkoff_db.workflowqueue
    node_id = str(uuid.uuid4())
    missing = uuid.uuid4()
    assert run(apply_node_patches(col, update_message(missing, node_patch("add", node_id, str(missing), "EXECUTING")))) is None

    execution_id = run(create_status(col))
    status_patch = [{"op": "replace", "path": "/status", "value": "COMPLETED"}]
    assert run(apply_node_patches(col, update_message(execution_id, status_patch))) is None
    assert run(col.find_one({"execution_id": execution_id}))["status"] == "EXECUTING"


def test_incomplete_node_value_falls_back():
    col = mongo.async_client.walkoff_db.workflowqueue
    execution_id = run(create_status(col))
    patches = node_patch("add", str(uuid.uuid4()), str(execution_id), "EXECUTING")
    del patches[0]["value"]["name"]
    assert run(apply_node_patches(col, update_message(execution_id, patches))) is None
    assert run(col.find_one({"execution_id": execution_id}))["node_statuses"] == {}


class StopListener(BaseException):
    pass


def test_listener_emits_node_and_workflow_updates(monkeypatch):
    col = mongo.async_client.walkoff_db.workflowqueue
    execution_id = run(create_status(col))
    node_id = str(uuid.uuid4())
    messages = [update_message(execution_id, node_patch("add", node_id, str(execution_id), "EXECUTING")),
                update_message(execution_id, node_patch("replace", node_id, str(execution_id), "SUCCESS",
                                                        result="done")),
                update_message(execution_id, node_patch("replace", str(uuid.uuid4()), str(execution_id), "SUCCESS")),
                UpdateMessage(execution_id=execution_id, workflow_id=uuid.uuid4(), type="workflow",
                              message=json.dumps([{"op": "replace", "path": "/status", "value": "COMPLETED"}]))]
    queue = [json.dumps(dict(message.dict(), execution_id=str(execution_id), workflow_id=str(message.workflow_id)))
             .encode() for message in messages]

    class FakeRedis:
        async def brpop(self, key):
            assert key == static.REDIS_RESULTS_QUEUE
            if not queue:
                raise StopListener()
            return key, queue.pop(0)

    class FakePool:
        async def __aenter__(self):
            return FakeRedis()

        async def __aexit__(self, *args):
            return False

    emitted = []

    async def emit(event, data, namespace=None):
        emitted.append((namespace, data))

    monkeypatch.setattr(results, "connect_to_aioredis_pool", lambda uri: FakePool())
    monkeypatch.setattr(results.sio, "emit", emit)
    with pytest.raises(StopListener):
        run(results.update_workflow_status())

    assert [(namespace, data.get("status")) for namespace, data in emitted] == [
        (static.SIO_NS_NODE, "EXECUTING"), (static.SIO_NS_NODE, "SUCCESS"), (static.SIO_NS_WORKFLOW, "COMPLETED")]
    assert emitted[1][1]["result"] == "done"
    doc = run(col.find_one({"execution_id": execution_id}))
    assert doc["status"] == "COMPLETED"
    assert list(doc["node_statuses"]) == [node_id]
    assert doc["node_statuses"][node_id]["status"] == "SUCCESS"
