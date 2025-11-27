from fastapi import FastAPI, HTTPException, BackgroundTasks
from pydantic import BaseModel
from app.config import settings
from app.solver import solve_quiz_task
from app.logger import get_logger

logger = get_logger()

app = FastAPI(title="TDS LLM Analysis Quiz Endpoint")

class QuizPayload(BaseModel):
    email: str
    secret: str
    url: str   # quiz URL

@app.post("/quiz")
async def quiz_endpoint(payload: QuizPayload, background_tasks: BackgroundTasks):
    logger.info(f"Received quiz request: {payload.url}")

    # Validate secret
    if payload.secret != settings.QUIZ_SECRET:
        raise HTTPException(status_code=403, detail="Invalid secret")

    # Validate email
    if payload.email != settings.HOST_EMAIL:
        raise HTTPException(status_code=400, detail="Email does not match")

    # Start background solver (does NOT delay HTTP response)
    background_tasks.add_task(solve_quiz_task, payload.dict())

    return {"status": "accepted", "message": "Solver started"}

@app.get("/health")
def health():
    return {"status": "OK"}
