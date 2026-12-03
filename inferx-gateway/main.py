import asyncio
from contextlib import asynccontextmanager
import json
import os
import uuid

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel
import redis.asyncio as redis

# --- Configuration ---
REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD") or None
REDIS_SSL = os.getenv("REDIS_SSL", "False").lower() in ("true", "1", "yes")

STREAM_NAME = "inferx_tasks"
REQUEST_TIMEOUT_SEC = float(os.getenv("REQUEST_TIMEOUT_SEC", "30"))

# Maps req_id -> asyncio.Future waiting for worker completion notification
pending_futures: dict[str, asyncio.Future] = {}
redis_client: redis.Redis | None = None
listener_task: asyncio.Task | None = None


class PredictRequest(BaseModel):
    image_base64: str


async def _pubsub_listener(client: redis.Redis) -> None:
    """Single background Pub/Sub listener that wakes up waiting request Futures."""
    while True:
        pubsub = client.pubsub()
        try:
            await pubsub.psubscribe("channel:*")
            async for message in pubsub.listen():
                if message.get("type") != "pmessage":
                    continue
                channel = message.get("channel", "")
                if ":" not in channel:
                    continue
                req_id = channel.split(":", 1)[1]
                future = pending_futures.get(req_id)
                if future is not None and not future.done():
                    future.set_result(True)
        except asyncio.CancelledError:
            await pubsub.close()
            raise
        except Exception as exc:
            print(f"Pub/Sub listener error: {exc}")
            await pubsub.close()
            await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize shared Redis pool and Pub/Sub listener on startup; clean up on shutdown."""
    global redis_client, listener_task
    redis_client = redis.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        db=0,
        password=REDIS_PASSWORD,
        ssl=REDIS_SSL,
        decode_responses=True,
        max_connections=200,
    )
    listener_task = asyncio.create_task(_pubsub_listener(redis_client))
    try:
        yield
    finally:
        if listener_task is not None:
            listener_task.cancel()
            try:
                await listener_task
            except asyncio.CancelledError:
                pass
        if redis_client is not None:
            await redis_client.aclose()


app = FastAPI(title="InferX API Gateway", lifespan=lifespan)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/api/predict")
async def predict(request: PredictRequest):
    """Enqueue an inference task onto the Redis Stream and await worker completion."""
    if redis_client is None:
        raise HTTPException(status_code=503, detail="Redis client not initialized")

    req_id = str(uuid.uuid4())
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    # Register the Future BEFORE pushing to Redis Stream to avoid Pub/Sub race conditions
    pending_futures[req_id] = future

    payload = json.dumps({"id": req_id, "image_base64": request.image_base64})

    try:
        await redis_client.xadd(STREAM_NAME, {"payload": payload})
        await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT_SEC)

        result_data = await redis_client.hget(f"result:{req_id}", "data")
        if result_data is None:
            raise HTTPException(status_code=503, detail="Inference result missing")

        return Response(content=result_data, media_type="application/json")
    except asyncio.TimeoutError:
        raise HTTPException(status_code=503, detail="Inference timed out")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Inference failed: {exc}")
    finally:
        pending_futures.pop(req_id, None)
        try:
            await redis_client.delete(f"result:{req_id}")
        except Exception:
            pass
