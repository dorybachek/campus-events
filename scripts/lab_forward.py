"""Open an ephemeral loopback port for a service during cluster checks."""

import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[1]
KUBECTL = ROOT / "scripts/lab-kubectl.sh"


# Контекстный менеджер открывает порт на 127.0.0.1 на время проверки.
# Номер свободного локального порта назначает kubectl. При выходе
# из with процесс проброса завершается даже при ошибке сценария.
@contextmanager
def forward(service, remote_port, *, namespace="events-monitoring", scheme="http"):
    with TemporaryDirectory(prefix="campus-forward-") as directory:
        log = Path(directory) / "kubectl.log"
        with log.open("wb") as output:
            process = subprocess.Popen(
                [str(KUBECTL), "-n", namespace, "port-forward", "--address", "127.0.0.1",
                 f"service/{service}", f":{remote_port}"],
                stdout=output, stderr=subprocess.STDOUT, cwd=ROOT,
            )
        try:
            deadline = monotonic() + 20
            prefix = "Forwarding from 127.0.0.1:"
            while monotonic() < deadline and process.poll() is None:
                for line in log.read_text().splitlines():
                    if line.startswith(prefix):
                        port = int(line[len(prefix):].split()[0])
                        break
                else:
                    sleep(0.2)
                    continue
                break
            else:
                raise RuntimeError(log.read_text() or f"Не открылся локальный порт для {service}.")
            yield f"{scheme}://127.0.0.1:{port}"
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
