"""Create independent, persistent credentials for the local security lab."""

import base64
import hashlib
import json
import os
import secrets
import subprocess
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".lab/stage10"
CREDENTIALS = STATE / "credentials.json"
NAMESPACE = "events-security"
KUBECTL = ROOT / "scripts/lab-kubectl.sh"


# При первой установке генерируем независимые секреты для каждого сервиса.
# Локальный файл создаётся с правами 0600, а при новом запуске те же
# реквизиты используются снова, чтобы сохранить доступ к данным.
def create_credentials():
    STATE.mkdir(mode=0o700, exist_ok=True)
    if not CREDENTIALS.exists():
        values = {
            field: secrets.token_hex(32)
            for field in (
                "ELASTIC_PASSWORD", "LOGSTASH_PASSWORD", "KIBANA_PASSWORD", "KIBANA_KEY",
                "KIBANA_OBJECTS_KEY", "GRAYLOG_PASSWORD", "GRAYLOG_PASSWORD_SECRET",
                "GRAYLOG_GELF_TOKEN", "MONGO_PASSWORD",
            )
        }
        values["SPLUNK_PASSWORD"] = "Aa1" + secrets.token_hex(24)
        values["SPLUNK_HEC_TOKEN"] = str(uuid4())
        values["GRAYLOG_ROOT_PASSWORD_SHA2"] = hashlib.sha256(values["GRAYLOG_PASSWORD"].encode()).hexdigest()
        fd = os.open(CREDENTIALS, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(values, file, indent=2)
    return read_credentials()


def read_credentials():
    return json.loads(CREDENTIALS.read_text())


# Ключи распределяются по небольшим Kubernetes Secret. Каждый рабочий
# компонент получает только те поля, которые ему нужны. Base64
# представляет содержимое для ресурса Kubernetes, не скрывая его
# криптографически. Доступ регулируется полномочиями к Secret.
def install():
    values = create_credentials()
    secrets_to_install = {
        "splunk-access": ["SPLUNK_PASSWORD", "SPLUNK_HEC_TOKEN"],
        "elastic-access": ["ELASTIC_PASSWORD"],
        "elk-ingest": ["LOGSTASH_PASSWORD"],
        "kibana-access": ["KIBANA_PASSWORD", "KIBANA_KEY", "KIBANA_OBJECTS_KEY"],
        "graylog-access": ["GRAYLOG_PASSWORD_SECRET", "GRAYLOG_ROOT_PASSWORD_SHA2", "GRAYLOG_GELF_TOKEN"],
        "graylog-mongo": ["MONGO_PASSWORD"],
    }
    manifest = {
        "apiVersion": "v1", "kind": "List", "items": [
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": NAMESPACE},
             "type": "Opaque", "data": {key: base64.b64encode(values[key].encode()).decode() for key in keys}}
            for name, keys in secrets_to_install.items()
        ],
    }
    subprocess.run([str(KUBECTL), "apply", "--server-side", "-f", "-"],
                   cwd=ROOT, input=json.dumps(manifest), text=True, check=True, timeout=20)


if __name__ == "__main__":
    install()
