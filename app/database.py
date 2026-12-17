# Общий пул подключений к PostgreSQL в одном процессе приложения. Адрес и
# учётные данные драйвер берёт из PGHOST, PGDATABASE и других переменных
# окружения, которые передаёт Docker или Kubernetes.
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

# dict_row позволяет обращаться к столбцам результата по имени. Малый пул
# ограничивает число соединений на одну реплику API. open=False откладывает
# подключение до lifespan, чтобы импорт Python-модуля сам его не создавал.
# Конструкция with pool.connection() фиксирует транзакцию при успехе
# и откатывает её при исключении.
pool = ConnectionPool(
    kwargs={"row_factory": dict_row, "connect_timeout": 3},
    min_size=1,
    max_size=8,
    timeout=3,
    check=ConnectionPool.check_connection,
    open=False,
)
