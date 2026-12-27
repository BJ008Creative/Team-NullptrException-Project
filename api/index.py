"""Production entry point for the Vercel Python runtime."""
import time
from threading import Lock

from sqlalchemy import select, text

from backend.db import Base, Department, Session, engine
from backend.main import app, run_maintenance
from backend.seed import reference_data


def initialize():
    # Serialize first deployment across concurrently starting functions.
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(310782)"))
        Base.metadata.create_all(conn)
        with Session(bind=conn) as db:
            if not db.scalar(select(Department.id).limit(1)):
                reference_data(db)
                db.flush()


initialize()
maintenance_lock = Lock()
next_maintenance = 0.0


@app.middleware("http")
async def maintain_on_activity(request, call_next):
    global next_maintenance
    if time.monotonic() >= next_maintenance and maintenance_lock.acquire(blocking=False):
        try:
            next_maintenance = time.monotonic() + 60
            run_maintenance()
        finally:
            maintenance_lock.release()
    return await call_next(request)
