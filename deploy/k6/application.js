// Профиль нагрузки учебного стенда. Запускается в контейнере k6 из
// run-stage6-load.sh. Один и тот же набор действий выполняется при
// одной и трёх репликах API для сравнения задержки и распределения.
import http from "k6/http";
import exec from "k6/execution";
import { check } from "k6";
import { Counter } from "k6/metrics";

const base = __ENV.EVENTS_LAB_BASE || "http://127.0.0.1:8092";
const adminPassword = __ENV.EVENTS_LAB_SECURE === "1" ? open("/events-password").trim() : null;
const origin = "https://127.0.0.1:8092";
const backends = {
  api1: new Counter("requests_api1"),
  api2: new Counter("requests_api2"),
  api3: new Counter("requests_api3"),
};
function requestHeaders(cookie) {
  return {
    "Content-Type": "application/json",
    ...(cookie ? { Cookie: cookie, Origin: origin } : {}),
  };
}

// constant-arrival-rate задаёт поток итераций в секунду. Это отличается
// от числа HTTP-запросов, поскольку запись может сопровождаться отменой.
// Пороги фиксируют допустимую долю ошибок, задержку и пропуски итераций.
export const options = {
  scenarios: {
    application: {
      executor: "constant-arrival-rate",
      rate: Number(__ENV.EVENTS_LAB_RATE || 100),
      timeUnit: "1s",
      duration: __ENV.EVENTS_LAB_DURATION || "30s",
      preAllocatedVUs: 20,
      maxVUs: 70,
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    http_req_duration: ["p(95)<300", "p(99)<600"],
    dropped_iterations: ["count==0"],
    checks: ["rate>0.99"],
  },
  summaryTrendStats: ["avg", "p(95)", "p(99)"],
  userAgent: "k6-events-local-lab",
};

// Проверяем результат конкретной операции и выбранный экземпляр API.
// Счётчик backend помогает увидеть фактическое распределение запросов.
function verify(response, status) {
  const backend = backends[response.headers["X-Api-Backend"]];
  if (backend) backend.add(1);
  return check(response, {
    "expected HTTP status": (result) => result.status === status,
    "HAProxy selected a backend": () => Boolean(backend),
  });
}

// До нагрузки заводим одно тестовое событие. Защищённый профиль
// также открывает сеанс администратора для записи и очистки.
// Учётные данные считываются из локального файла, смонтированного
// только для процесса теста.
export function setup() {
  let cookie = null;
  if (adminPassword) {
    const login = http.post(base + "/api/session", JSON.stringify({ username: "admin", password: adminPassword }), {
      headers: { "Content-Type": "application/json", Origin: origin },
      tags: { name: "sign in fixture" },
    });
    const session = login.cookies["__Host-events_session"]?.[0];
    if (login.status !== 200 || !session) throw new Error("Could not sign in to the load fixture");
    cookie = "__Host-events_session=" + session.value;
  }
  const event = {
    title: "Нагрузочная проверка " + new Date().toISOString(),
    description: "Временное событие локального теста",
    starts_at: "2030-12-10T12:00:00+03:00",
    capacity: 1000,
  };
  const result = http.post(base + "/api/events", JSON.stringify(event), { headers: requestHeaders(cookie), tags: { name: "create fixture" } });
  if (result.status !== 201) throw new Error("Could not create the load fixture");
  return { id: result.json("id"), cookie };
}

// Девять итераций из десяти читают каталог. Десятая занимает и затем
// освобождает место. ID участника и ключ записи зависят от номера
// итерации, чтобы отдельные попытки не конфликтовали на имени.
export default function ({ id, cookie }) {
  const iteration = exec.scenario.iterationInTest;
  if (iteration % 10 !== 0) {
    const response = http.get(base + "/api/events", { tags: { name: "catalog" } });
    verify(response, 200);
    return;
  }

  const requestKey = "00000000-0000-4000-8000-" + iteration.toString(16).padStart(12, "0");
  const path = base + "/api/events/" + id + "/registrations";
  const result = http.post(path, JSON.stringify({
    attendee: "Участник " + iteration,
    request_key: requestKey,
  }), { headers: requestHeaders(cookie), tags: { name: "register" } });
  verify(result, 201);
  if (result.status === 201) {
    verify(http.del(path + "/" + result.json("id"), null, { headers: requestHeaders(cookie), tags: { name: "cancel" } }), 204);
  }
}

// После нагрузки удаляем временное событие и завершаем сеанс.
// Статистика измеряется для сценария приложения, а результаты
// отдельных операций видны в метках запроса.
export function teardown({ id, cookie }) {
  const response = http.del(base + "/api/events/" + id, null, { headers: requestHeaders(cookie), tags: { name: "remove fixture" } });
  if (response.status !== 204) console.error("Could not remove the fixture, HTTP " + response.status);
  if (cookie) http.del(base + "/api/session", null, { headers: requestHeaders(cookie), tags: { name: "sign out fixture" } });
}

// Компактный отчёт печатается в JSON для сохранения run-stage6-load.sh.
// В нём отдельно видны количество итераций, HTTP RPS, пропуски
// и число запросов к каждому экземпляру API.
export function handleSummary(data) {
  const values = (name) => data.metrics[name]?.values || {};
  return {
    stdout: JSON.stringify({
      iterations: values("iterations").count,
      dropped: values("dropped_iterations").count || 0,
      requests: values("http_reqs").count,
      rps: values("http_reqs").rate,
      failed: values("http_req_failed").rate,
      p95_ms: values("http_req_duration")["p(95)"],
      p99_ms: values("http_req_duration")["p(99)"],
      backends: Object.fromEntries(Object.keys(backends).map((name) => [
        name, values("requests_" + name).count || 0,
      ])),
    }, null, 2) + "\n",
  };
}
