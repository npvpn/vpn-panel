from datetime import UTC, datetime

from app import scheduler
from app.utils.device_metrics import refresh

scheduler.add_job(refresh, "interval", minutes=1, next_run_time=datetime.now(UTC), coalesce=True, max_instances=1)
