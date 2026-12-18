import os

from celery import Celery

app = Celery("adops", broker=os.environ["CELERY_BROKER_URL"], include=["app.tasks.jobs"])
app.conf.update(task_ignore_result=True, task_acks_late=True, task_reject_on_worker_lost=True,
                worker_prefetch_multiplier=1, broker_connection_retry_on_startup=True)
