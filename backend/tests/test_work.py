import asyncio
from io import BytesIO
import json
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest
from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

from app import auth, storage
from app.services import work_agent, work_files
from app.services.work_office import edit_office, inspect_office, render_office


@pytest.mark.parametrize(
    ("kind", "items", "edits", "touched"),
    [
        ("pptx", [{"title": "Quarterly review", "layout": "two_columns", "bullets": ["Earlier forecast"],
                   "rightBullets": ["Check costs"], "notes": "Review with finance."}],
         [{"op": "replace_text", "index": 1, "old": "Earlier forecast", "new": "Updated forecast"}],
         "ppt/slides/slide1.xml"),
        ("docx", [{"kind": "paragraph", "text": "Earlier forecast"},
                  {"kind": "table", "headers": ["Owner"], "rows": [["Finance"]]}],
         [{"op": "replace_text", "index": 2, "old": "Earlier forecast", "new": "Updated forecast"}],
         "word/document.xml"),
        ("xlsx", [{"name": "Budget", "rows": [["Forecast", 30], ["Total", {"formula": "=SUM(B1:B1)"}],
                                            ["Plain text", "=SUM(B1:B1)"]]}],
         [{"op": "set_cell", "sheet": "Budget", "cell": "B1", "value": 45}],
         "xl/worksheets/sheet1.xml"),
    ],
)
def test_office_create_and_edit_preserves_untouched_parts(kind, items, edits, touched):
    source = render_office(kind, "Report", items)
    revised = edit_office(source, kind, edits)
    with ZipFile(BytesIO(source)) as before, ZipFile(BytesIO(revised)) as after:
        assert before.namelist() == after.namelist()
        assert [name for name in before.namelist() if before.read(name) != after.read(name)] == [touched]
    if kind == "pptx":
        slides = Presentation(BytesIO(revised)).slides
        assert "Updated forecast" in [shape.text for shape in slides[0].shapes if shape.has_text_frame]
        assert slides[0].notes_slide.notes_text_frame.text == "Review with finance."
    elif kind == "docx":
        doc = Document(BytesIO(revised))
        assert doc.paragraphs[1].text == "Updated forecast"
        assert doc.tables[0].cell(1, 0).text == "Finance"
    else:
        sheet = load_workbook(BytesIO(revised))["Budget"]
        assert sheet["B1"].value == 45 and sheet["B1"].font.bold
        assert sheet["B2"].data_type == "f" and sheet["B2"].value == "=SUM(B1:B1)"
        assert sheet["B3"].data_type == "s" and sheet["B3"].value == "=SUM(B1:B1)"


def test_reject_wrong_office_kind_and_active_formulas():
    doc = render_office("docx", "Brief", [{"kind": "paragraph", "text": "Example"}])
    with pytest.raises(ValueError, match="extension"):
        inspect_office(doc, "xlsx")
    with pytest.raises(ValueError, match="local cell formula"):
        render_office("xlsx", "Unauthorized formula", [{"name": "Example", "rows": [[{"formula": "=HYPERLINK(A1)"}]]}])


@pytest.fixture
async def work_client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(storage, "_conversations", {})
    monkeypatch.setattr(storage, "_initialized", False)
    monkeypatch.setattr(auth, "_sessions", {})
    from app.main import app

    owner, other = uuid4().hex, uuid4().hex
    own = {"Authorization": f"Bearer {await auth.create_session(owner)}"}
    foreign = {"Authorization": f"Bearer {await auth.create_session(other)}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        yield client, own, foreign, owner
    storage.flush_save()


@pytest.mark.parametrize("endpoint", [None, "http://127.0.0.1:11434"])
async def test_work_stream_upload_revision_retry_and_history(work_client, monkeypatch, endpoint):
    client, own, foreign, owner = work_client
    response = await client.post("/api/conversations", headers=own, json={"mode": "work", "model": "work-model"})
    assert response.status_code == 200
    conversation = response.json()["conversation"]["id"]
    route = f"/api/work/{conversation}/files"
    assert (await client.get(route)).status_code == 401
    assert (await client.get(route, headers=foreign)).status_code == 404
    assert (await client.options("/api/chat", headers={
        "Origin": "http://localhost", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    })).status_code == 200
    invalid = await client.post(f"{route}?filename=Source.docx", headers=own, content=b"not a zip")
    assert invalid.status_code == 400
    docx = render_office("docx", "Project brief", [{"kind": "paragraph", "text": "Draft forecast"}])
    response = await client.post(f"{route}?filename=Source.docx", headers=own, content=docx)
    assert response.status_code == 201
    source = response.json()["file"]
    source_route = f"{route}/{source['id']}"
    assert (await client.get(source_route, headers=foreign)).status_code == 404
    other_conversation = (await client.post("/api/conversations", headers=own,
                                           json={"mode": "work", "model": "work-model"})).json()["conversation"]["id"]
    assert (await client.get(f"/api/work/{other_conversation}/files/{source['id']}", headers=own)).status_code == 404

    inspect = {"action": "inspect_work_file", "args": {"fileId": source["id"]}}
    edit = {"action": "edit_work_file", "args": {"fileId": source["id"], "edits": [
        {"op": "replace_text", "index": 2, "old": "Draft forecast", "new": "Final forecast"},
    ]}}
    create = {"action": "create_work_file", "args": {"format": "pptx", "title": "Summary",
              "items": [{"title": "Forecast", "bullets": ["Final forecast"]}]}}
    reply = {"action": "reply", "args": {"text": "The revision and presentation are ready."}}
    responses = iter([inspect, edit, edit, create, reply])

    async def resolve_model():
        return "work-model", endpoint

    async def fake_stream(model, messages, on_chunk, options):
        assert model == "work-model" and options.base_url == endpoint and options.local_only
        assert not options.api_key
        action = next(responses)
        if action == edit:
            assert any("Draft forecast" in message["content"] for message in messages)
        options.on_thinking("Preparing the next action.")
        on_chunk(json.dumps(action))

    monkeypatch.setattr(work_agent, "local_work_model", resolve_model)
    monkeypatch.setattr(work_agent, "stream_chat", fake_stream)
    response = await client.post("/api/chat", headers=own, json={
        "model": "ignored-client-model", "conversationId": conversation, "mode": "work",
        "messages": [{"role": "user", "content": "Revise the brief and create a presentation."}],
    })
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events[-1]["type"] == "done", response.text
    streamed_files = [event["file"] for event in events if event["type"] == "work_file"]
    assert [file["format"] for file in streamed_files] == ["docx", "pptx"]
    revised, deck = streamed_files
    assert revised["parentId"] == source["id"]
    preview = await client.get(f"{route}/{revised['id']}/preview", headers=own)
    assert preview.json()["items"][1]["text"] == "Final forecast"
    assert (await client.get(source_route, headers=own)).content == docx
    assert len(Presentation(BytesIO((await client.get(f"{route}/{deck['id']}", headers=own)).content)).slides) == 1
    storage.flush_save()
    storage._conversations.clear()
    monkeypatch.setattr(storage, "_initialized", False)
    reopened = (await client.get(f"/api/conversations/{conversation}", headers=own)).json()["conversation"]
    assert reopened["mode"] == "work"
    assert reopened["messages"][-1]["workFiles"] == streamed_files
    assert all(event["status"] == "done" for event in reopened["messages"][-1]["timeline"])
    assert len((await client.get(route, headers=own)).json()["files"]) == 3
    assert (await client.delete(f"/api/conversations/{conversation}", headers=own)).status_code == 200
    assert work_files.list_files(conversation, owner) == []


async def test_stop_work_discards_unfinished_draft(work_client, monkeypatch):
    client, own, _, _ = work_client
    conversation = (await client.post("/api/conversations", headers=own,
                                      json={"mode": "work", "model": "work-model"})).json()["conversation"]["id"]
    started = asyncio.Event()
    action = {"action": "create_work_file", "args": {"format": "xlsx", "title": "Unfinished",
              "items": [{"name": "Work", "rows": [[1]]}], "finish": False}}

    async def resolve_model():
        return "work-model", None

    async def fake_stream(model, messages, on_chunk, options):
        if any("draftId" in message["content"] for message in messages[1:] if message["role"] == "user"):
            started.set()
            await options.signal.wait()
        else:
            on_chunk(json.dumps(action))

    monkeypatch.setattr(work_agent, "local_work_model", resolve_model)
    monkeypatch.setattr(work_agent, "stream_chat", fake_stream)
    request = asyncio.create_task(client.post("/api/chat", headers=own, json={
        "model": "work-model", "conversationId": conversation, "mode": "work",
        "messages": [{"role": "user", "content": "Create a workbook."}],
    }))
    try:
        await asyncio.wait_for(started.wait(), 6)
        assert (await client.post("/api/chat/stop", headers=own, json={"conversationId": conversation})).json()["ok"]
        await asyncio.wait_for(request, 5)
        assert (await client.get(f"/api/work/{conversation}/files", headers=own)).json() == {"files": []}
    finally:
        if not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)


async def test_work_refuses_non_loopback_ollama(monkeypatch):
    async def chat_assignment(_category):
        return "example-model"

    monkeypatch.setattr(work_agent, "get_model_assignment", chat_assignment)
    monkeypatch.delenv("KASALIX_LOCAL_ENGINE", raising=False)
    monkeypatch.setenv("OLLAMA_URL", "https://example.invalid")
    with pytest.raises(ValueError, match="server computer"):
        await work_agent.local_work_model()
