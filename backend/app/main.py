from fastapi import FastAPI

app = FastAPI(
    title="After Sales Agent API",
    description="Enterprise After Sales Agent System",
    version="0.1.0",
)


@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "service": "after-sales-agent",
    }
