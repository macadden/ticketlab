"""RabbitMQ broker and Celery result backend URLs (05-async.md, S-12).

The URLs embed passwords: never log them or put them in error bodies.
"""

from urllib.parse import quote

from app.infrastructure.settings import RABBITMQ_USER, RABBITMQ_VHOST, Settings

RESULT_BACKEND_DB = 1


def broker_url(settings: Settings) -> str:
    password = quote(settings.rabbitmq_password.get_secret_value(), safe="")
    return (
        f"amqp://{RABBITMQ_USER}:{password}@{settings.rabbitmq_host}:{settings.rabbitmq_port}"
        f"/{RABBITMQ_VHOST}"
    )


def result_backend_url(settings: Settings) -> str:
    password = quote(settings.redis_password.get_secret_value(), safe="")
    return f"redis://:{password}@{settings.redis_host}:{settings.redis_port}/{RESULT_BACKEND_DB}"
