# Отдельный HTTP-слушатель Prometheus. API и worker используют этот общий
# менеджер, чтобы поднять метрики на внутреннем порту Kubernetes.
import os
from contextlib import contextmanager

from prometheus_client import start_http_server


@contextmanager
def serve_metrics():
    # В раннем профиле без мониторинга переменная отсутствует. В этом случае
    # приложение работает без дополнительного порта. finally завершает
    # сервер и ждёт его поток при остановке процесса.
    port = os.getenv("METRICS_PORT")
    if not port:
        yield
        return

    server, thread = start_http_server(int(port))
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
