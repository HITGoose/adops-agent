import os
from functools import lru_cache

from celery import Celery


@lru_cache
def broker() -> Celery:
    return Celery("adops", broker=os.environ["CELERY_BROKER_URL"])


def dispatch(kind: str, task_id: str) -> None:
    broker().send_task(f"adops.{kind}", args=[task_id])
