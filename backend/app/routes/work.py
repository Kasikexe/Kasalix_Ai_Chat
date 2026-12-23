"""Authenticated Office uploads, content previews, and downloads."""

import asyncio
from urllib.parse import quote

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response

from ..deps import user_id_from_request
from ..services import work_files
from ..services.work_office import MAX_FILE_BYTES, MIME_TYPES, inspect_office, inspect_sheet_rows

router = APIRouter()


def _error(error: ValueError) -> JSONResponse:
    return JSONResponse({"error": str(error)}, status_code=404 if isinstance(error, work_files.WorkSessionMissing) else 400)


@router.get("/{conversation}/files")
async def list_files(conversation: str, request: Request):
    owner = user_id_from_request(request)
    try:
        await work_files.require_work_session(conversation, owner)
        return {"files": await asyncio.to_thread(work_files.list_files, conversation, owner)}
    except ValueError as error:
        return _error(error)


@router.post("/{conversation}/files", status_code=201)
async def upload(conversation: str, request: Request, filename: str = Query(max_length=160)):
    owner = user_id_from_request(request)
    try:
        await work_files.require_work_session(conversation, owner)
        name, kind = work_files.filename(filename)
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_FILE_BYTES:
                return JSONResponse({"error": "Choose a file up to 20 MB."}, status_code=413)
            data.extend(chunk)
        payload = bytes(data)
        await asyncio.to_thread(inspect_office, payload, kind, 0, 1)
        return {"file": await work_files.save_file(conversation, owner, name, kind, payload, source="upload")}
    except ValueError as error:
        return _error(error)


@router.get("/{conversation}/files/{file_id}/preview")
async def preview(conversation: str, file_id: str, request: Request, offset: int = Query(0, ge=0),
                  limit: int = Query(8, ge=1, le=20), sheet: str | None = Query(None, max_length=31)):
    owner = user_id_from_request(request)
    try:
        await work_files.require_work_session(conversation, owner)
        file, data = await asyncio.to_thread(work_files.read_file, conversation, owner, file_id)
        if sheet and file["format"] == "xlsx":
            return await asyncio.to_thread(inspect_sheet_rows, data, sheet, offset, limit)
        return await asyncio.to_thread(inspect_office, data, file["format"], offset, limit)
    except ValueError as error:
        return _error(error)


@router.get("/{conversation}/files/{file_id}")
async def download(conversation: str, file_id: str, request: Request):
    owner = user_id_from_request(request)
    try:
        await work_files.require_work_session(conversation, owner)
        file, data = await asyncio.to_thread(work_files.read_file, conversation, owner, file_id)
        return Response(data, media_type=MIME_TYPES[file["format"]], headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(file['name'], safe='')}",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
        })
    except ValueError as error:
        return _error(error)
