// frontend/src/js/features/session-prompts.js

/** Редактирует независимые черновики инструкций до применения к сессии. */
import { authenticatedRequest } from "./auth/api.js";
import { clearSession, refreshSession, subscribeSession } from "./auth/session.js";

const API = "/api/v1/session/prompts";

export function bindSessionPrompts(root) {
  const trigger = root.querySelector("[data-prompts-trigger]");
  const opener = root.querySelector("[data-prompts-open]");
  const dialog = root.querySelector("[data-session-prompts]");
  const find = (name) => dialog.querySelector(`[data-prompts-${name}]`);
  const group = find("group");
  const tabs = find("tabs");
  const panel = find("panel");
  const editor = find("text");
  const status = find("status");
  const apply = find("apply");
  const restore = find("restore");
  const entries = new Map();
  const drafts = new Map();
  let active;
  let session;
  let generation = 0;
  let busy = false;
  let hadOverrides = false;

  function paintState() {
    const entry = entries.get(active);
    editor.disabled = busy;
    group.disabled = busy || !entries.size;
    apply.disabled = busy || !drafts.size;
    restore.disabled = busy || !entry || (!entry.modified && !drafts.has(active));
    find("length").textContent = entry ? `${editor.value.length} / ${editor.maxLength}` : "";
    for (const button of tabs.children) {
      const id = button.dataset.promptId;
      const row = entries.get(id);
      button.textContent = row.title + (drafts.has(id) ? " · черновик" : row.modified ? " · изменён" : "");
      button.disabled = busy;
    }
  }

  function showPrompt(id) {
    active = id;
    const row = entries.get(id);
    panel.hidden = !row;
    if (!row) return paintState();
    editor.value = drafts.get(id) ?? row.text;
    find("label").textContent = row.title;
    find("version").textContent = `${row.service} · Версия ${row.version.slice(0, 12)} · ${row.modified ? "Изменён для сессии" : "Исходный"}`;
    find("fields").textContent = row.fields.length ? `Данные задания: ${row.fields.map(field => `{{${field}}}`).join(", ")}` : "";
    for (const button of tabs.children) {
      const selected = button.dataset.promptId === id;
      button.setAttribute("aria-selected", String(selected));
      button.tabIndex = selected ? 0 : -1;
      if (selected) panel.setAttribute("aria-labelledby", button.id);
    }
    paintState();
  }

  function showGroup(preferred) {
    const ids = [...entries.values()].filter(row => row.group === group.value).map(row => row.id);
    tabs.replaceChildren(...ids.map((id, index) => {
      const tab = root.createElement("button");
      tab.type = "button";
      tab.id = `sessionPromptTab${index}`;
      tab.dataset.promptId = id;
      tab.setAttribute("role", "tab");
      tab.setAttribute("aria-controls", panel.id);
      tab.addEventListener("click", () => showPrompt(id));
      return tab;
    }));
    showPrompt(ids.includes(preferred) ? preferred : ids[0]);
  }

  function loadCatalog(payload, preferred = active) {
    entries.clear();
    payload.prompts.forEach(row => entries.set(row.id, row));
    const groups = [...new Set(payload.prompts.map(row => row.group))];
    group.replaceChildren(...groups.map(name => {
      const option = root.createElement("option");
      option.value = option.textContent = name;
      return option;
    }));
    if (entries.has(preferred)) group.value = entries.get(preferred).group;
    editor.maxLength = payload.max_length;
    showGroup(preferred);
  }

  async function request(method, suffix = "", data) {
    const started = generation;
    busy = true;
    paintState();
    try {
      const response = await authenticatedRequest(API + suffix, method, data);
      return started === generation ? response : null;
    } catch (error) {
      if (started !== generation) return null;
      if (error.status === 401) clearSession();
      else status.textContent = error.message || "Редактор временно недоступен.";
      return null;
    } finally {
      if (started === generation) {
        busy = false;
        paintState();
      }
    }
  }

  function close() {
    if (!busy && (!drafts.size || window.confirm("Закрыть окно и сбросить неприменённые правки?"))) {
      drafts.clear();
      dialog.close();
    }
  }

  subscribeSession(value => {
    const next = value.authenticated ? value.session?.session_id ?? value.user?.user_id : null;
    opener.disabled = !next;
    trigger.title = next ? "" : "Войдите, чтобы просматривать и изменять промпты";
    if (session === next) return;
    session = next;
    generation++;
    busy = false;
    hadOverrides = false;
    entries.clear();
    drafts.clear();
    editor.value = "";
    panel.hidden = true;
    tabs.replaceChildren();
    status.textContent = "Сессия завершена. Временные изменения сброшены.";
    if (dialog.open) dialog.close();
  });
  opener.addEventListener("click", async () => {
    if (busy || opener.disabled) return;
    panel.hidden = true;
    dialog.showModal();
    status.textContent = "Загружаем каталог…";
    const payload = await request("GET");
    if (!payload) return;
    loadCatalog(payload);
    const modified = payload.prompts.some(row => row.modified);
    status.textContent = hadOverrides && !modified ? "Сессионные правки сброшены. Применяются исходные инструкции."
      : modified ? "Изменения применены для текущей сессии." : "Применяются исходные инструкции.";
    hadOverrides = modified;
  });
  group.addEventListener("change", () => showGroup());
  tabs.addEventListener("keydown", event => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    const buttons = [...tabs.children];
    const index = buttons.indexOf(event.target);
    if (index < 0) return;
    event.preventDefault();
    const target = event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1
      : (index + (event.key === "ArrowLeft" ? -1 : 1) + buttons.length) % buttons.length;
    buttons[target].click();
    buttons[target].focus();
  });
  editor.addEventListener("input", () => {
    if (editor.value === entries.get(active).text) drafts.delete(active);
    else drafts.set(active, editor.value);
    status.textContent = drafts.size ? "Есть неприменённые изменения." : "";
    paintState();
  });
  restore.addEventListener("click", async () => {
    const id = active;
    const payload = await request("DELETE", `/${encodeURIComponent(id)}/override`);
    if (!payload) return;
    drafts.delete(id);
    loadCatalog(payload, id);
    hadOverrides = payload.prompts.some(row => row.modified);
    status.textContent = "Промпт восстановлен из исходного кода.";
  });
  apply.addEventListener("click", async () => {
    const payload = await request("PUT", "", { overrides: Object.fromEntries(drafts) });
    if (!payload) return;
    drafts.clear();
    hadOverrides = payload.prompts.some(row => row.modified);
    dialog.close();
  });
  dialog.querySelectorAll("[data-prompts-close]").forEach(button => button.addEventListener("click", close));
  dialog.addEventListener("cancel", event => { event.preventDefault(); close(); });
  dialog.addEventListener("close", () => opener.focus());
  root.addEventListener("visibilitychange", () => {
    if (!root.hidden && dialog.open) void refreshSession().catch(() => {});
  });
}
