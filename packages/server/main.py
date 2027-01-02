import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional, Tuple

from auth import APIKeyAuthMiddleware, negotiated_subprotocol, validate_auth_config
from database import Base, async_session_maker, engine, sqlite_write_lock
from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from graph_layout import build_incremental_graph_update
from models import EventModel, SessionModel
from pricing import calculate_cost as _calculate_llm_cost
from retention import prune_old_sessions
from routers import events, memories, sessions
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from ws_manager import manager

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


async def _periodic_prune() -> None:
    """Periodically execute database session pruning."""
    interval_raw = os.getenv("AGENTSCOPE_PRUNE_INTERVAL_SECONDS", "3600")
    try:
        interval = int(interval_raw)
    except ValueError:
        interval = 3600

    while True:
        try:
            await asyncio.sleep(interval)
            await prune_old_sessions()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.error(f"Periodic pruning encountered error: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Refuse to start with placeholder/short API keys; warn on blank values.
    validate_auth_config()
    # Initialize DB schema
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # Prune old sessions on startup
    await prune_old_sessions()
    # Periodic pruning worker
    prune_task = asyncio.create_task(_periodic_prune())
    try:
        yield
    finally:
        prune_task.cancel()
        try:
            await prune_task
        except asyncio.CancelledError:
            pass
        # Teardown connection pool
        await engine.dispose()


app = FastAPI(
    title="AgentScope Observability Server",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS configuration (allow environment-driven explicit origin allowlist)
cors_origins_raw = os.getenv("CORS_ALLOW_ORIGINS", "http://localhost:3000")
cors_origins = [o.strip() for o in cors_origins_raw.split(",") if o.strip()]

# API-key auth for /api and /ws (a no-op unless AGENTSCOPE_API_KEY(S) is set).
# Added before CORSMiddleware so CORS wraps it: preflights need no key and
# 401 responses still carry CORS headers. /health and the docs stay public.
app.add_middleware(APIKeyAuthMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    # Lets the dashboard read the export filename chosen by the server.
    expose_headers=["Content-Disposition"],
)

# Mount REST routers (protected by APIKeyAuthMiddleware when auth is enabled)
app.include_router(sessions.router, prefix="/api")
app.include_router(events.router, prefix="/api")
app.include_router(memories.router, prefix="/api")


@app.get("/health")
def health_check():
    """Verify application status and version."""
    return {"status": "ok", "version": "1.0.0"}


def merge_payloads(existing: dict, incoming: dict) -> dict:
    """Merge incoming event payload with existing without overwriting empties."""
    merged = dict(existing)
    for k, v in incoming.items():
        if v is not None and v != "" and v != []:
            merged[k] = v
        elif k not in merged:
            merged[k] = v
    return merged


async def handle_sdk_event(message: dict) -> None:
    sess_id = message.get("session_id")
    msg_type = message.get("type")
    if not sess_id:
        return

    if msg_type == "event":
        event_data = message.get("event")
        if event_data:
            await process_single_event(event_data, sess_id)
    elif msg_type == "events_batch":
        events = message.get("events") or []
        for event_data in events:
            if event_data:
                await process_single_event(event_data, sess_id)


async def process_single_event(event_data: dict, sess_id: str) -> None:
    required_fields = ["event_id", "event_type", "agent_name", "agent_type", "status"]
    if not all(field in event_data for field in required_fields):
        logging.warning("Skipping malformed event due to missing required fields")
        return

    persisted = await _persist_event(event_data, sess_id)
    if persisted is None:
        return
    db_event, session = persisted

    # Side effects run after the write lock is released, so a slow UI socket
    # or Mem0 never holds up other writers.
    try:
        # Trigger memory extraction asynchronously if this was an llm_end event
        if db_event.event_type == "llm_end":
            try:
                from mem0_integration import add_memory_async

                merged_payload = db_event.payload or {}
                prompts = merged_payload.get("prompts") or []
                completion = merged_payload.get("completion") or ""
                if prompts and completion:
                    prompt_text = (
                        "\n".join(prompts)
                        if isinstance(prompts, list)
                        else str(prompts)
                    )
                    combined_text = f"Input:\n{prompt_text}\n\nOutput:\n{completion}"
                    await add_memory_async(
                        combined_text,
                        session_id=sess_id,
                        agent_name=db_event.agent_name,
                    )
            except Exception as ex:
                logging.error(f"Error triggering Mem0 async memory addition: {ex}")
        # 5. Broadcast updated event to session UI subscribers
        ui_event = {
            "event_id": db_event.event_id,
            "session_id": db_event.session_id,
            "parent_event_id": db_event.parent_event_id,
            "event_type": db_event.event_type,
            "agent_name": db_event.agent_name,
            "agent_type": db_event.agent_type,
            "timestamp": db_event.timestamp.replace(tzinfo=timezone.utc).isoformat(),
            "latency_ms": db_event.latency_ms,
            "status": db_event.status,
            "payload": db_event.payload,
        }
        await manager.broadcast_to_session_ui(
            sess_id, {"type": "event", "session_id": sess_id, "event": ui_event}
        )

        # 6. Stream the incremental DAG node/edge for this event. The full
        # layout is not recomputed per event; clients resync it on demand.
        try:
            node, edge = build_incremental_graph_update(db_event)
            await manager.broadcast_graph_update(sess_id, node=node, edge=edge)
        except Exception as ge:
            logging.error(f"Error broadcasting live DAG update: {ge}")

        # 7. Broadcast updated session aggregates to global UI subscribers
        session_data = {
            "status": session.status,
            "total_tokens": session.total_tokens,
            "total_cost_usd": float(session.total_cost_usd),
            "error_count": session.error_count,
            "agent_count": session.agent_count,
        }
        await manager.broadcast_session_update(sess_id, session_data)
    except Exception as e:
        logging.error(f"Error broadcasting SDK event to UI clients: {e}")


async def _persist_event(
    event_data: dict, sess_id: str
) -> Optional[Tuple[EventModel, SessionModel]]:
    """Write one SDK event and its session aggregates in one transaction.

    The event and the aggregate update commit or roll back together; the
    SAVEPOINT around the event insert only absorbs a duplicate insert. On
    SQLite this relies on SQLAlchemy emitting BEGIN (see
    ``database.configure_sqlite_engine``, #329).

    Runs under ``sqlite_write_lock`` so concurrent SDK clients cannot make
    each other fail with "database is locked" on SQLite (#323). Returns the
    stored event and session, or None on failure, which is logged with the
    event and session it concerns.
    """
    committed = False
    async with sqlite_write_lock(async_session_maker), async_session_maker() as db:
        try:
            # 1. Resolve Session
            stmt = select(SessionModel).where(SessionModel.session_id == sess_id)
            res = await db.execute(stmt)
            session = res.scalars().first()
            if not session:
                session = SessionModel(
                    session_id=sess_id,
                    name=f"session_{sess_id[:8]}",
                    status="running",
                    started_at=datetime.now(timezone.utc),
                )
                db.add(session)
                await db.commit()
                await db.refresh(session)

            # 2. Parse Timestamp
            ts_str = event_data.get("timestamp")
            if ts_str:
                ts_str = ts_str.replace("Z", "+00:00")
                ts = datetime.fromisoformat(ts_str)
            else:
                ts = datetime.now(timezone.utc)

            payload = event_data.get("payload") or {}

            # Variables to track prior state for idempotent updates
            is_new_event = False
            prev_status = None
            prev_tokens = 0
            prev_cost = 0.0

            # 3. Create or Update Telemetry Event atomically
            try:
                async with db.begin_nested():
                    event_stmt = select(EventModel).where(
                        EventModel.session_id == sess_id,
                        EventModel.event_id == event_data["event_id"],
                    )
                    event_res = await db.execute(event_stmt)
                    db_event = event_res.scalars().first()

                    if db_event:
                        prev_status = db_event.status
                        if db_event.event_type == "llm_end":
                            merged_payload = db_event.payload or {}
                            prompt_tokens = merged_payload.get("prompt_tokens") or 0
                            completion_tokens = (
                                merged_payload.get("completion_tokens") or 0
                            )
                            prev_tokens = merged_payload.get("total_tokens") or (
                                prompt_tokens + completion_tokens
                            )
                            model = merged_payload.get("model") or ""
                            prev_cost = _calculate_llm_cost(
                                model, prompt_tokens, completion_tokens
                            )

                        # Update existing event properties
                        db_event.event_type = event_data["event_type"]
                        db_event.status = event_data["status"]
                        if event_data.get("latency_ms") is not None:
                            db_event.latency_ms = event_data["latency_ms"]
                        db_event.payload = merge_payloads(
                            db_event.payload or {}, payload
                        )
                    else:
                        is_new_event = True
                        db_event = EventModel(
                            event_id=event_data["event_id"],
                            session_id=sess_id,
                            parent_event_id=event_data.get("parent_event_id"),
                            event_type=event_data["event_type"],
                            agent_name=event_data["agent_name"],
                            agent_type=event_data["agent_type"],
                            timestamp=ts,
                            latency_ms=event_data.get("latency_ms"),
                            status=event_data["status"],
                            payload=payload,
                        )
                        db.add(db_event)
                    await db.flush()
            except IntegrityError:
                # Concurrent insert collision: only the SAVEPOINT was rolled
                # back, so retry the lookup-and-merge in the same transaction.
                event_stmt = select(EventModel).where(
                    EventModel.session_id == sess_id,
                    EventModel.event_id == event_data["event_id"],
                )
                event_res = await db.execute(event_stmt)
                db_event = event_res.scalars().first()
                if db_event is None:
                    # Not a duplicate of this session's event (e.g. a foreign
                    # key or another session's event_id): nothing to merge.
                    raise
                prev_status = db_event.status
                if db_event.event_type == "llm_end":
                    merged_payload = db_event.payload or {}
                    prompt_tokens = merged_payload.get("prompt_tokens") or 0
                    completion_tokens = merged_payload.get("completion_tokens") or 0
                    prev_tokens = merged_payload.get("total_tokens") or (
                        prompt_tokens + completion_tokens
                    )
                    model = merged_payload.get("model") or ""
                    prev_cost = _calculate_llm_cost(
                        model, prompt_tokens, completion_tokens
                    )

                is_new_event = False
                db_event.event_type = event_data["event_type"]
                db_event.status = event_data["status"]
                if event_data.get("latency_ms") is not None:
                    db_event.latency_ms = event_data["latency_ms"]
                db_event.payload = merge_payloads(db_event.payload or {}, payload)

            # 4. Update session metrics dynamically and idempotently
            if is_new_event:
                if event_data["status"] == "error":
                    session.error_count += 1

                agent_name = db_event.agent_name
                if agent_name:
                    with db.no_autoflush:
                        agent_stmt = select(func.count(EventModel.event_id)).where(
                            EventModel.session_id == sess_id,
                            EventModel.agent_name == agent_name,
                        )
                        agent_res = await db.execute(agent_stmt)
                        count = agent_res.scalar() or 0
                    if count <= 1:
                        session.agent_count += 1
                if db_event.event_type == "llm_end":
                    merged_payload = db_event.payload or {}
                    prompt_tokens = merged_payload.get("prompt_tokens") or 0
                    completion_tokens = merged_payload.get("completion_tokens") or 0
                    tokens = merged_payload.get("total_tokens") or (
                        prompt_tokens + completion_tokens
                    )
                    if tokens:
                        session.total_tokens += tokens

                    model = merged_payload.get("model") or ""
                    cost = _calculate_llm_cost(model, prompt_tokens, completion_tokens)
                    session.total_cost_usd += cost
            else:
                # Event already existed: handle status transition deltas
                if prev_status != "error" and event_data["status"] == "error":
                    session.error_count += 1
                elif prev_status == "error" and event_data["status"] != "error":
                    session.error_count = max(0, session.error_count - 1)

                # Handle token/cost deltas if we are currently at llm_end
                if db_event.event_type == "llm_end":
                    merged_payload = db_event.payload or {}
                    prompt_tokens = merged_payload.get("prompt_tokens") or 0
                    completion_tokens = merged_payload.get("completion_tokens") or 0
                    new_tokens = merged_payload.get("total_tokens") or (
                        prompt_tokens + completion_tokens
                    )
                    model = merged_payload.get("model") or ""
                    new_cost = _calculate_llm_cost(
                        model, prompt_tokens, completion_tokens
                    )

                    token_delta = new_tokens - prev_tokens
                    cost_delta = new_cost - prev_cost

                    session.total_tokens += token_delta
                    session.total_cost_usd += cost_delta

            # Implicit session status synchronization from root terminal events
            if db_event.event_type == "chain_end" and not db_event.parent_event_id:
                session.status = "completed"
                session.ended_at = ts
            elif db_event.event_type == "chain_error" and not db_event.parent_event_id:
                session.status = "failed"
                session.ended_at = ts

            await db.commit()
            committed = True
            await db.refresh(session)
            await db.refresh(db_event)
            return db_event, session

        except Exception as e:
            await db.rollback()
            if committed:
                outcome = "stored it but could not reload it for broadcast"
            else:
                outcome = (
                    "failed to persist event or session aggregates; "
                    "rolled back, the event was not stored"
                )
            logging.error(
                "SDK event %s (type %s) for session %s: %s: %s: %s",
                _log_safe(event_data.get("event_id")),
                _log_safe(event_data.get("event_type")),
                _log_safe(sess_id),
                outcome,
                type(e).__name__,
                e,
            )
    return None


def _log_safe(value: object) -> str:
    """Strip CR/LF so client-supplied values cannot forge log lines."""
    return str(value).replace("\r", "").replace("\n", "")


@app.websocket("/ws")
async def websocket_route(
    websocket: WebSocket,
    client_type: str = Query(...),
    session_id: Optional[str] = Query(None),
):
    """WebSocket router distinguishing SDK telemetry feeds from browser views.

    Credentials were already checked by APIKeyAuthMiddleware.
    """
    subprotocol = negotiated_subprotocol(websocket)

    if client_type == "sdk":
        await manager.connect_sdk(websocket, subprotocol=subprotocol)
        try:
            while True:
                data = await websocket.receive_text()
                if len(data) > 10 * 1024 * 1024:  # 10 MiB max message
                    logging.warning("WebSocket message too large (%d bytes), dropping", len(data))
                    continue
                message = json.loads(data)
                if message.get("type") in ("event", "events_batch"):
                    await handle_sdk_event(message)
        except WebSocketDisconnect:
            manager.disconnect_sdk(websocket)
            try:
                await websocket.close()
            except Exception:
                pass
        except Exception as e:
            logging.error(f"WebSocket exception in SDK loop: {e}")
            manager.disconnect_sdk(websocket)
            try:
                await websocket.close()
            except Exception:
                pass

    elif client_type == "ui":
        await manager.connect_ui(websocket, session_id, subprotocol=subprotocol)
        try:
            while True:
                # Keep connection open, UI clients only listen to broadcasts
                await websocket.receive_text()
        except WebSocketDisconnect:
            manager.disconnect_ui(websocket, session_id)
            try:
                await websocket.close()
            except Exception:
                pass
        except Exception as e:
            logging.error(f"WebSocket exception in UI client loop: {e}")
            manager.disconnect_ui(websocket, session_id)
            try:
                await websocket.close()
            except Exception:
                pass
