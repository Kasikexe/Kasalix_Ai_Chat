"""Conversations CRUD — mirrors backend/src/routes/conversations.ts."""

from __future__ import annotations

import os
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..deps import user_id_from_request
from ..storage import (
    add_message,
    create_conversation,
    delete_conversation,
    delete_message,
    get_all_conversations,
    get_conversation,
    update_conversation,
)
from ..models import make_message
from ..reasoning_preferences import get_reasoning_preferences
from ..services.plugins.manager import list_plugin_modes
from ..utils import is_path_inside, is_protected_path

router = APIRouter()


@router.post("/{conv_id}/revert-file")
async def revert_file(conv_id: str, request: Request) -> dict:
    """Restore a journaled file only if it still matches the agent's version."""
    owner = user_id_from_request(request)
    conv = await get_conversation(conv_id, owner)
    if not conv:
        return JSONResponse({"error": "Not found"}, status_code=404)
    body = await request.json()
    path = body.get("filePath")
    root = conv.get("workspacePath")
    if not isinstance(path, str) or not isinstance(root, str):
        return JSONResponse({"error": "Invalid workspace or file path"}, status_code=400)
    path = os.path.abspath(path)
    if is_protected_path(root, path) or not await is_path_inside(root, path):
        return JSONResponse({"error": "Access denied"}, status_code=403)
    changes = conv.get("fileChanges") or []
    entry = next ( (item for item in changes if item.get("filePath") == path), None )
    if not entry or not entry.get("originalAvailable") or not entry.get("snapshotAvailable"):
        return JSONResponse({"error": "A complete undo snapshot is not available for this file"}, status_code=409)
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8", newline="") as stream:
                current = stream.read()
        else:
            current = None
        if current != entry.get("expectedContent"):
            return JSONResponse({"error": "The file changed since Koding last edited it. Review it before reverting."}, status_code=409)
        original = entry.get("originalContent")
        if original is None:
            if current is not None:
                os.remove(path)
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="") as stream:
                stream.write(original)
        await update_conversation(conv_id, owner, {"fileChanges": [item for item in changes if item is not entry]})
        return {"success": True}
    except (OSError, UnicodeError):
        return JSONResponse({"error": "Could not restore file"}, status_code=500)


@router.get("")
async def list_conversations(request: Request) -> dict:
    owner_id = user_id_from_request(request)
    convs = await get_all_conversations(owner_id)
    return {"conversations": convs}


@router.post("/sync")
async def sync_conversations(request: Request):
    from .chat import active_run_preview, read_json_object

    body = await read_json_object(request)
    if body is None or not isinstance(body.get("known"), dict):
        return JSONResponse({"error": "Known conversation revisions are required"}, status_code=400)
    owner = user_id_from_request(request)
    conversations = await get_all_conversations(owner)
    known = body["known"]
    active = body.get("conversationId")
    ids = {conv["id"] for conv in conversations}
    return {
        "conversations": [
            {**{key: value for key, value in conv.items() if key != "agentState"},
             "pendingPlan": bool((conv.get("agentState") or {}).get("pendingPlan"))}
            for conv in conversations if known.get(conv["id"]) != conv["updatedAt"]
        ],
        "deleted": list(known.keys() - ids),
        "liveRun": active_run_preview(active, owner) if isinstance(active, str) and active in ids else None,
        "reasoningPreferences": get_reasoning_preferences(owner),
    }


@router.get("/{conv_id}")
async def get_one(conv_id: str, request: Request) -> dict:
    owner_id = user_id_from_request(request)
    conv = await get_conversation(conv_id, owner_id)
    if not conv:
        return JSONResponse({"error": "Not found"}, status_code=404)
    return {"conversation": conv}


@router.post("")
async def create_one(request: Request) -> dict:
    try:
        owner_id = user_id_from_request(request)
        body = await request.json()
        model = body.get("model")
        if not model:
            return JSONResponse({"error": "model is required"}, status_code=400)
        plugin_mode_id = body.get("pluginModeId")
        plugin_selection = None
        if plugin_mode_id is not None:
            plugin_mode = next((item for item in await list_plugin_modes() if item["id"] == plugin_mode_id), None)
            if not plugin_mode or plugin_mode["baseMode"] != (body.get("mode") or "chat"):
                return JSONResponse({"error": "Plugin mode is unavailable or does not match the conversation mode"}, status_code=400)
            selected_id = body.get("pluginItemId")
            if selected_id is not None:
                selected = next((item for item in plugin_mode["welcome"]["items"] if item["id"] == selected_id), None)
                if not selected:
                    return JSONResponse({"error": "Plugin selection is unavailable"}, status_code=400)
                plugin_selection = {"id": selected["id"], "label": selected["label"], "instructions": selected["instructions"], "memory": plugin_mode["memory"]}
        elif body.get("pluginItemId") is not None:
            return JSONResponse({"error": "Plugin mode is required for a selection"}, status_code=400)
        conv = await create_conversation(
            model,
            owner_id,
            body.get("title"),
            body.get("mode"),
            body.get("workspacePath"),
            plugin_mode_id,
            plugin_selection,
        )
        return {"conversation": conv}
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e) or "Failed to create"}, status_code=500)


@router.put("/{conv_id}")
async def update_one(conv_id: str, request: Request) -> dict:
    try:
        owner_id = user_id_from_request(request)
        updates = await request.json()
        for immutable in ("id", "ownerId", "mode"):
            updates.pop(immutable, None)
        updates.pop("remoteRuns", None)
        updates.pop("sessionPromptCache", None)
        conv = await update_conversation(conv_id, owner_id, updates)
        if not conv:
            return JSONResponse({"error": "Not found"}, status_code=404)
        return {"conversation": conv}
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e) or "Failed to update"}, status_code=500)


@router.delete("/{conv_id}")
async def delete_one(conv_id: str, request: Request) -> dict:
    owner_id = user_id_from_request(request)
    conversation = await get_conversation(conv_id, owner_id)
    ok = await delete_conversation(conv_id, owner_id)
    if not ok:
        return JSONResponse({"error": "Not found"}, status_code=404)
    from ..agent import close_conversation_resources
    from .chat import active_runs

    active = active_runs.get(conv_id)
    if active and active.get("ownerId") == owner_id:
        active["signal"].set()
    if conversation and conversation.get("mode") == "work":
        from ..services.work_files import delete_files

        await delete_files(conv_id, owner_id)
    await close_conversation_resources(owner_id, conv_id)
    return {"success": True}


@router.post("/{conv_id}/messages")
async def add_one_message(conv_id: str, request: Request) -> dict:
    try:
        owner_id = user_id_from_request(request)
        body = await request.json()
        role = body.get("role")
        content = body.get("content")
        if not role or not content:
            return JSONResponse({"error": "role and content are required"}, status_code=400)
        conv = await add_message(conv_id, owner_id, make_message(role, content, timestamp=body.get("timestamp")))
        if not conv:
            return JSONResponse({"error": "Conversation not found"}, status_code=404)
        return {"conversation": conv}
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e) or "Failed to add message"}, status_code=500)


@router.delete("/{conv_id}/messages/{index}")
async def delete_one_message(conv_id: str, index: str, request: Request) -> dict:
    try:
        owner_id = user_id_from_request(request)
        try:
            msg_index = int(index)
        except ValueError:
            return JSONResponse({"error": "Invalid message index"}, status_code=400)
        if msg_index < 0:
            return JSONResponse({"error": "Invalid message index"}, status_code=400)
        conv = await delete_message(conv_id, owner_id, msg_index)
        if not conv:
            return JSONResponse({"error": "Conversation or message not found"}, status_code=404)
        return {"conversation": conv}
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e) or "Failed to delete message"}, status_code=500)
