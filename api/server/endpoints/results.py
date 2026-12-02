import json
import logging
import re
import traceback

import jsonpatch
import pymongo
from fastapi import APIRouter
from pydantic import ValidationError

from api.server.db.mongo import mongo
from api.server.db.workflowresults import WorkflowStatus, UpdateMessage, NodeStatus
from api.server.utils.socketio import sio
from common import async_mongo_helpers as mongo_helpers
from common.config import config, static
from common.redis_helpers import connect_to_aioredis_pool

logger = logging.getLogger("API")
router = APIRouter()

WORKFLOW_STREAM_GLOB = "workflow_stream"
ACTION_STREAM_GLOB = "action_stream"

NODE_PATCH_PATH = re.compile(r"^/node_statuses/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
                             re.IGNORECASE)


async def apply_node_patches(wfq_col, message: UpdateMessage):
    """
    Applies add/replace patches of whole node statuses as one atomic $set, instead of reading, re-validating and
    replacing the entire workflow status (which grows with every node) for each message.
    Returns the patched node statuses by id, or None if the patches need the generic read-patch-replace path.
    """
    updates, query = {}, {"execution_id": message.execution_id}
    for patch in json.loads(message.message):
        match = NODE_PATCH_PATH.match(patch.get("path", ""))
        if not match or patch.get("op") not in ("add", "replace") or "value" not in patch:
            return None
        field = f"node_statuses.{match.group(1)}"
        try:
            updates[field] = dict(NodeStatus(**patch["value"]))
        except ValidationError:
            return None
        if patch["op"] == "replace":
            query[field] = {"$exists": True}

    if not updates:
        return None

    updated = await wfq_col.find_one_and_update(query, {"$set": updates},
                                                projection={field: True for field in updates},
                                                return_document=pymongo.ReturnDocument.AFTER)
    if updated is None:
        return None
    return {node_id: NodeStatus(**node) for node_id, node in updated["node_statuses"].items()}


async def update_workflow_status():
    async with connect_to_aioredis_pool(config.REDIS_URI) as redis:
        wfq_col = mongo.async_client.walkoff_db.workflowqueue
        node_id_regex = r"/node_statuses/([0-9a-f]{8}\-[0-9a-f]{4}\-[0-9a-f]{4}\-[0-9a-f]{4}\-[0-9a-f]{12})"
        while True:
            try:
                logger.debug("Waiting for results...")
                message = (await redis.brpop(static.REDIS_RESULTS_QUEUE))[1]
                message = UpdateMessage(**json.loads(message.decode()))

                if message.type != "workflow":
                    node_statuses = await apply_node_patches(wfq_col, message)
                    if node_statuses is not None:
                        for patch in json.loads(message.message):
                            node_id = re.search(node_id_regex, patch["path"], re.IGNORECASE).group(1)
                            await sio.emit(
                                static.SIO_EVENT_LOG,
                                json.loads(node_statuses[node_id].json()),
                                namespace=static.SIO_NS_NODE
                            )
                        continue

                old_workflow_status = await mongo_helpers.get_item(wfq_col, WorkflowStatus, message.execution_id,
                                                                   id_key="execution_id")
                patch = jsonpatch.JsonPatch.from_string(message.message)
                new_workflow_status = WorkflowStatus(**patch.apply(old_workflow_status.dict()))
                update_wfs: WorkflowStatus = await mongo_helpers.update_item(wfq_col, WorkflowStatus,
                                                                             message.execution_id,
                                                                             new_workflow_status,
                                                                             id_key="execution_id")

                if message.type == "workflow":
                    update_wfs.to_response()
                    await sio.emit(static.SIO_EVENT_LOG, json.loads(update_wfs.json()),
                                   namespace=static.SIO_NS_WORKFLOW)
                else:
                    for patch in json.loads(message.message):
                        node_id = re.search(node_id_regex, patch["path"], re.IGNORECASE).group(1)
                        await sio.emit(static.SIO_EVENT_LOG, json.loads(update_wfs.node_statuses[node_id].json()),
                                       namespace=static.SIO_NS_NODE)
            except Exception as e:
                traceback.print_exc()
