"""Declares the RabbitMQ topology whenever the worker connects (docs/spec/05-async.md, S-12).

Celery declares only the queues a worker consumes, and nothing would declare the dead-letter
exchange and its queue, or the queue where the timers of expiry_wait and expiry_tick end: RabbitMQ
then drops those messages silently.
"""

from typing import Any

from celery import bootsteps

from app.infrastructure.celery_config import dead_letter_queue, task_queues, wait_queues


class DeclareTopology(bootsteps.StartStopStep):
    # Runs again after every reconnection. Consuming starts in Celery's last step (the event loop),
    # so this always comes first, whatever its order among the other steps.
    requires = ("celery.worker.consumer.connection:Connection",)

    def start(self, parent: Any) -> None:
        with parent.connection.channel() as channel:
            for queue in (dead_letter_queue(), *task_queues(), *wait_queues()):
                queue(channel).declare()
