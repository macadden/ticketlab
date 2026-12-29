"""The real application with its Beat periods cut to one second. Mounted by test_periodic_worker.py;
never in app/."""

from datetime import timedelta

from app.worker.celery_app import celery_app

celery_app.conf.beat_schedule = {
    name: {**entry, "schedule": timedelta(seconds=1), "options": {**entry["options"], "expires": 1}}
    for name, entry in celery_app.conf.beat_schedule.items()
}
