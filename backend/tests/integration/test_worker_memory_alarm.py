"""A task retry due while RabbitMQ blocks publishers is not lost (05-async.md, "Celery
application").

Under a memory alarm the broker stops reading from connections that publish. The worker's retries
wait for it instead of failing: with short timeouts in the worker, a retry that cannot be published
would send its task to dead_letter.
"""

import time

from app.infrastructure.celery_config import create_producer_app
from tests.containers import rabbitmq_server, wait_until
from tests.integration.workers import log_lines, running_worker, throwaway_env

DUE_S = 4
ALARM_PAST_DUE_S = 12


def test_a_retry_due_during_a_memory_alarm_waits_for_the_broker(backend_image: str) -> None:
    with rabbitmq_server() as rabbit:
        with running_worker(backend_image, throwaway_env(rabbit), probe_tasks=True) as worker:
            producer = create_producer_app(rabbit.settings)
            sent = producer.send_task(
                "probe_fails_once", countdown=DUE_S, ignore_result=True, queue="default"
            )
            producer.close()
            rabbit.ctl("set_vm_memory_high_watermark", "0.00001")
            time.sleep(DUE_S + ALARM_PAST_DUE_S)
            assert "memory" in rabbit.ctl("eval", "rabbit_alarm:get_alarms().")
            assert not log_lines(worker, task_id=sent.id, event="task.succeeded")
            rabbit.ctl("set_vm_memory_high_watermark", "0.6")
            wait_until(
                lambda: bool(log_lines(worker, task_id=sent.id, event="task.succeeded")),
                "the second attempt",
                timeout_s=40,
            )
            queues = rabbit.ctl("list_queues", "--vhost", "ticketlab", "name", "messages")
            assert dict(line.split() for line in queues.splitlines()[1:])["dead_letter"] == "0"
            assert log_lines(worker, event="task.failed") == []
            assert len(log_lines(worker, task_id=sent.id, event="task.retry_scheduled")) == 1
