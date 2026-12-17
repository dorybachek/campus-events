"use strict";

// Этот файл управляет готовой HTML-страницей без отдельного фреймворка.
// Сначала получает каталог и текущую сессию, затем переключает разделы,
// открывает формы и вызывает HTTP API через единый адрес сайта.
const byId = (id) => document.getElementById(id);
const calendar = new Intl.DateTimeFormat("ru", { dateStyle: "long", timeStyle: "short" });
const reportClock = new Intl.DateTimeFormat("ru", { dateStyle: "short", timeStyle: "medium" });

const eventForm = byId("event-form");
const bookingForm = byId("booking-form");
const eventDialog = byId("event-dialog");
const bookingDialog = byId("booking-dialog");

// Состояние текущей вкладки. events содержит последний ответ каталога,
// mode выбирает вид страницы, а editing и booking держат выбранное
// мероприятие, пока открыта форма. previousBooking хранит данные
// незавершённой попытки и её ключ для безопасного повтора.
let events = [];
let mode = "catalog";
let editing = null;
let booking = null;
let previousBooking = null;
let authRequired = true;
let account = null;
let registrations = {};
let reports = [];
const roleNames = { student: "Студент", organizer: "Организатор", admin: "Администратор" };

// localStorage запоминает ссылки на сделанные в этом браузере записи и CSV.
// Повреждённое или старое значение не должно ломать загрузку страницы,
// поэтому чтение возвращает запасное значение при ошибке JSON.
function readState(key, fallback) {
  try {
    return JSON.parse(localStorage.getItem(key)) ?? fallback;
  } catch {
    return fallback;
  }
}

// В защищённом режиме ключи localStorage содержат ID текущей учётки.
// Это разделяет списки при переключении пользователей в одном браузере.
// Права проверяет сервер независимо от содержимого localStorage.
function storeKey(name) {
  return "campus-" + name + (authRequired ? "-" + account?.id : "");
}

// Обновляем вкладки, подпись роли и списки после входа или выхода. Гость
// защищённого стенда видит каталог. Организатор и администратор видят
// управление, а раздел пользователей предназначен для администратора.
function setAccount(user) {
  account = user;
  registrations = authRequired && !user ? {} : readState(storeKey("registrations"), {});
  reports = authRequired && !user ? [] : readState(storeKey("reports"), []);
  byId("manage-tab").hidden = authRequired && !["admin", "organizer"].includes(user?.role);
  byId("users-tab").hidden = user?.role !== "admin";
  byId("signin").hidden = !authRequired || Boolean(user);
  byId("signout").hidden = !user;
  byId("account").hidden = !user;
  byId("account").textContent = user ? user.username + " · " + roleNames[user.role] : "";
  selectMode("catalog");
}

// Общий способ вызвать API. Относительный URL отправляет запрос на тот же
// адрес, что обслуживает страницу. Браузер сам прикладывает cookie сессии.
// Ответы 204 пустые, остальные успешные ответы разбираем как JSON.
async function api(path, method = "GET", body) {
  const options = { method, cache: "no-store" };
  if (body !== undefined) {
    options.body = JSON.stringify(body);
    options.headers = { "Content-Type": "application/json" };
  }
  const response = await fetch("/api" + path, options);
  if (!response.ok) {
    // Ограничение частоты действует в шлюзе, а его тело может отличаться
    // от JSON-ошибки FastAPI. Для 429 показываем отдельное объяснение.
    if (response.status === 429) throw new Error("Достигнут лимит запросов. Повторите через минуту.");
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail : "Ошибка запроса (" + response.status + ")");
  }
  return response.status === 204 ? null : response.json();
}

// Создаём DOM-узлы отдельно от их содержимого. textContent отображает
// название мероприятия и другое пользовательское значение как текст.
function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

// Общие уведомления живут в области role=status, а ошибки конкретной формы
// показываются возле её полей. Видимость меняется атрибутом hidden.
function notice(message, error = false) {
  const status = byId("status");
  status.textContent = message;
  status.classList.toggle("is-error", error);
  status.hidden = !message;
}

function setFormError(form, message = "") {
  const node = form.querySelector(".form-error");
  node.textContent = message;
  node.hidden = !message;
}

// Кнопка с асинхронным действием временно блокируется на время запроса.
// finally возвращает возможность нажать кнопку даже после ошибки.
function button(label, action, options = {}) {
  const node = element("button", label, options.className);
  node.type = "button";
  node.disabled = Boolean(options.disabled);
  node.addEventListener("click", async () => {
    node.disabled = true;
    try {
      await action();
    } catch (error) {
      notice(error.message, true);
    } finally {
      node.disabled = false;
    }
  });
  return node;
}

// Одинаковые данные каталога используются в списке событий и в управлении.
// Набор кнопок зависит от режима страницы, роли, наличия свободных мест
// и записи, сделанной текущим пользователем в этом браузере.
function drawEvents() {
  const cards = events.map((event) => {
    const card = element("article", "", "event-card");
    const date = element("time", calendar.format(new Date(event.starts_at)), "event-date");
    date.dateTime = event.starts_at;
    const availability = event.available === 0 ? "Мест нет" : event.available + " из " + event.capacity + " мест свободно";
    const actions = element("div", "", "actions");
    if (mode === "manage") {
      actions.append(
        button("Изменить", () => editEvent(event), { className: "secondary" }),
        button("Заказать CSV", () => createReport(event)),
        button("Удалить", () => removeEvent(event), { className: "text-button" })
      );
    } else if (authRequired && !account) {
      actions.append(button("Войти для записи", () => openLogin(), { disabled: event.available === 0 }));
    } else if (registrations[event.id]) {
      actions.append(element("span", "Вы записаны", "signed-up"),
        button("Отменить запись", () => cancelBooking(event), { className: "secondary" }));
    } else {
      actions.append(button("Записаться", () => openBooking(event), { disabled: event.available === 0 }));
    }
    card.append(date, element("h2", event.title), element("p", event.description, "description"),
      element("p", availability, "availability"), actions);
    return card;
  });
  byId("events").replaceChildren(...cards);
  if (cards.length === 0) byId("events").append(element("p", "В каталоге пока нет мероприятий.", "empty"));
}

async function loadEvents() {
  events = await api("/events");
  drawEvents();
}

// Переключение экрана обновляет заголовок, доступность разделов и ARIA-состояние.
// При входе в управление перечитываются статусы выгрузок, а при открытии
// административной вкладки грузится список пользователей.
function selectMode(next) {
  mode = next;
  byId("catalog-tab").setAttribute("aria-pressed", String(mode === "catalog"));
  byId("manage-tab").setAttribute("aria-pressed", String(mode === "manage"));
  byId("users-tab").setAttribute("aria-pressed", String(mode === "users"));
  const [title, description] = {
    catalog: ["События кампуса", "Выберите мероприятие и забронируйте место."],
    manage: ["Управление событиями", "Создавайте мероприятия и выгружайте список участников."],
    users: ["Пользователи", "Создавайте аккаунты и назначайте роли."],
  }[mode];
  byId("view-title").textContent = title;
  byId("view-description").textContent = description;
  byId("new-event").hidden = mode !== "manage";
  byId("new-user").hidden = mode !== "users";
  byId("events").hidden = mode === "users";
  byId("users").hidden = mode !== "users";
  notice("");
  drawEvents();
  drawReports();
  if (mode === "manage") refreshReportList();
  if (mode === "users") loadUsers().catch((error) => notice(error.message, true));
}

async function loadUsers() {
  const users = await api("/admin/users");
  // Пользователь мог уйти со страницы, пока сервер готовил список. В таком
  // случае больше не перерисовываем административный раздел.
  if (mode !== "users") return;
  const rows = users.map((user) => {
    const row = element("li");
    row.append(element("strong", user.username));
    if (user.role === "admin") {
      row.append(element("span", roleNames[user.role]));
      return row;
    }
    const role = element("select");
    role.setAttribute("aria-label", "Роль " + user.username);
    role.append(new Option(roleNames.student, "student"), new Option(roleNames.organizer, "organizer"));
    role.value = user.role;
    const actions = element("div", "", "actions");
    actions.append(role, button("Сохранить роль", async () => {
      await api("/admin/users/" + user.id + "/role", "PUT", { role: role.value });
      notice("Роль обновлена.");
    }, { className: "secondary" }));
    row.append(actions);
    return row;
  });
  byId("user-list").replaceChildren(...rows);
}

function openLogin() {
  const form = byId("login-form");
  form.reset();
  setFormError(form);
  byId("login-dialog").showModal();
}

// Одна форма используется и для создания, и для редактирования. Поле
// datetime-local ожидает местное время без часового пояса, поэтому при
// открытии приводим сохранённое время к часовому поясу браузера.
function editEvent(event = null) {
  editing = event;
  eventForm.reset();
  setFormError(eventForm);
  byId("event-form-title").textContent = event ? "Редактирование события" : "Новое событие";
  if (event) {
    const localDate = new Date(event.starts_at);
    localDate.setMinutes(localDate.getMinutes() - localDate.getTimezoneOffset());
    eventForm.elements.title.value = event.title;
    eventForm.elements.description.value = event.description;
    eventForm.elements.starts_at.value = localDate.toISOString().slice(0, 16);
    eventForm.elements.capacity.value = event.capacity;
  }
  eventDialog.showModal();
}

// Удаление просит подтверждение. После ответа сервера заново читаем каталог,
// чтобы вместимость и список отражали данные API.
async function removeEvent(event) {
  if (!window.confirm("Удалить «" + event.title + "»?")) return;
  await api("/events/" + event.id, "DELETE");
  await loadEvents();
  notice("Мероприятие удалено.");
}

// Новая форма записи начинает новую попытку с чистым request_key.
// Пока пользователь повторяет отправку одной формы, ключ сохраняется.
function openBooking(event) {
  booking = event;
  previousBooking = null;
  bookingForm.reset();
  setFormError(bookingForm);
  byId("booking-event").textContent = event.title;
  bookingDialog.showModal();
}

// Сначала дожидаемся подтверждения отмены на сервере, потом снимаем локальную
// отметку. Повторное чтение каталога показывает освободившееся место.
async function cancelBooking(event) {
  const id = registrations[event.id];
  await api("/events/" + event.id + "/registrations/" + id, "DELETE");
  delete registrations[event.id];
  localStorage.setItem(storeKey("registrations"), JSON.stringify(registrations));
  await loadEvents();
  notice("Запись отменена.");
}

// Раздел CSV перечисляет заказы из localStorage. У каждого задания есть ID
// и время заказа. После завершения отображаем время готовности и ссылку
// на серверный маршрут скачивания, который проверит права ещё раз.
function drawReports() {
  byId("reports").hidden = mode !== "manage" || reports.length === 0;
  const statuses = { pending: "Ожидает отправки", queued: "В очереди", ready: "Готова", removed: "Удалена" };
  const rows = reports.map((report) => {
    const entry = element("li");
    const summary = element("div");
    const meta = element("p", "", "report-meta");
    if (report.created_at) {
      meta.append("Заказана ", reportTime(report.created_at), " · ");
    }
    meta.append(statuses[report.state]);
    if (report.state === "ready" && report.completed_at) {
      meta.append(" ", reportTime(report.completed_at));
    }
    summary.append(element("strong", report.title), meta);
    entry.append(summary);
    if (report.state === "ready") {
      const download = element("a", "Скачать CSV");
      download.href = "/api/reports/" + report.id + "/csv";
      entry.append(download);
    }
    return entry;
  });
  byId("report-list").replaceChildren(...rows);
}

function reportTime(timestamp) {
  const date = element("time", reportClock.format(new Date(timestamp)));
  date.dateTime = timestamp;
  return date;
}

// Запрашиваем статус только для ещё незавершённых или старых записей без
// временных меток. 404 означает удалённое задание. Сравнение массивов
// в конце защищает от записи в состояние новой учётки, если владелец
// вкладки успел выйти или войти во время запроса.
async function refreshReports() {
  const currentReports = reports;
  const key = storeKey("reports");
  for (const report of currentReports) {
    if (report.state === "removed" || (report.state === "ready" && report.created_at && report.completed_at)) {
      continue;
    }
    const response = await fetch("/api/reports/" + report.id, { cache: "no-store" });
    if (response.status === 404) {
      report.state = "removed";
    } else if (response.ok) {
      const { state, created_at, completed_at } = await response.json();
      if (report.state !== "ready" || state === "ready") {
        Object.assign(report, { state, created_at, completed_at });
      }
    }
  }
  if (currentReports === reports) {
    localStorage.setItem(key, JSON.stringify(currentReports));
    drawReports();
  }
}

function refreshReportList() {
  return refreshReports().catch((error) => notice(error.message, true));
}

// Заказ начинается со статуса pending. API создаёт задание в БД и отвечает
// раньше, чем worker сформирует CSV. Статус перечитывается отдельно.
async function createReport(event) {
  const job = await api("/events/" + event.id + "/reports", "POST");
  reports.unshift({ id: job.id, title: event.title, state: "pending", created_at: job.created_at });
  localStorage.setItem(storeKey("reports"), JSON.stringify(reports));
  drawReports();
  notice("Выгрузка заказана.");
}

// Общая обвязка отправки диалогов. Блокирует кнопку до завершения запроса
// и оставляет ошибку в открытой форме, чтобы можно было исправить поля.
function bindForm(form, action) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = true;
    setFormError(form);
    try {
      await action(new FormData(form));
    } catch (error) {
      if (form.closest("dialog").open) setFormError(form, error.message);
      else notice(error.message, true);
    } finally {
      submit.disabled = false;
    }
  });
}

// Дата вводится в часовом поясе браузера. На сервер отправляем ISO-время с
// часовым поясом, а вместимость преобразуем в число.
bindForm(eventForm, async (fields) => {
  const data = {
    title: fields.get("title"),
    description: fields.get("description"),
    starts_at: new Date(fields.get("starts_at")).toISOString(),
    capacity: Number(fields.get("capacity")),
  };
  await (editing ? api("/events/" + editing.id, "PUT", data) : api("/events", "POST", data));
  eventDialog.close();
  await loadEvents();
  notice("Мероприятие сохранено.");
});

// Если ответ потерялся, повтор с прежним именем отправит тот же UUID.
// Сервер вернёт ID уже созданной записи. При изменении имени начинается
// новая попытка с новым ключом.
bindForm(bookingForm, async (fields) => {
  const attendee = fields.get("attendee").trim();
  if (!previousBooking || previousBooking.attendee !== attendee) {
    previousBooking = { attendee, request_key: crypto.randomUUID() };
  }
  const result = await api("/events/" + booking.id + "/registrations", "POST", previousBooking);
  registrations[booking.id] = result.id;
  localStorage.setItem(storeKey("registrations"), JSON.stringify(registrations));
  bookingDialog.close();
  await loadEvents();
  notice("Вы записаны на мероприятие.");
});

for (const control of document.querySelectorAll("[data-close]")) {
  control.addEventListener("click", () => control.closest("dialog").close());
}
byId("catalog-tab").addEventListener("click", () => selectMode("catalog"));
byId("manage-tab").addEventListener("click", () => selectMode("manage"));
byId("new-event").addEventListener("click", () => editEvent());
byId("refresh-reports").addEventListener("click", refreshReportList);
byId("users-tab").addEventListener("click", () => selectMode("users"));
byId("signin").addEventListener("click", openLogin);
// Сначала отзываем сессию на сервере. Только после успеха интерфейс
// возвращается в режим гостя и сбрасывает текущие локальные списки.
byId("signout").addEventListener("click", async () => {
  try {
    await api("/session", "DELETE");
    setAccount(null);
  } catch (error) {
    notice(error.message, true);
  }
});
byId("new-user").addEventListener("click", () => {
  byId("user-form").reset();
  setFormError(byId("user-form"));
  byId("user-dialog").showModal();
});
bindForm(byId("login-form"), async (fields) => {
  const user = await api("/session", "POST", Object.fromEntries(fields));
  byId("login-dialog").close();
  setAccount(user);
});
bindForm(byId("user-form"), async (fields) => {
  await api("/admin/users", "POST", Object.fromEntries(fields));
  byId("user-dialog").close();
  notice("Пользователь создан.");
  await loadUsers();
});
// При старте две независимые операции идут параллельно. Сессия отвечает
// за доступные вкладки, а запрос каталога наполняет список событий.
Promise.all([
  api("/session").then((session) => {
    authRequired = session.required;
    setAccount(session.user);
  }),
  loadEvents(),
]).catch((error) => notice(error.message, true));
