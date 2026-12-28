from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.workflow.service import build_service

load_dotenv()

app = FastAPI(title="Azure AI Provisioning Assistant")

service = build_service()   # ASSISTANT_MODE=mock (default) or live


class ChatIn(BaseModel):
    session_id: str
    message: str


class ConfirmIn(BaseModel):
    session_id: str
    plan_id: str
    approve: bool
    accept_cost: bool = False


@app.get("/", include_in_schema=False)
def ui():
    return FileResponse(Path(__file__).parent / "web" / "index.html")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/chat")
def chat(body: ChatIn):
    return service.handle_chat(body.session_id, body.message)


@app.post("/confirm")
def confirm(body: ConfirmIn):
    return service.handle_confirm(body.session_id, body.plan_id, body.approve, body.accept_cost)


@app.get("/status/{session_id}")
def status(session_id: str):
    return service.handle_status(session_id)
