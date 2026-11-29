const endpoint = "/api/cad-developers";
const normalizeName = name => name.trim().normalize("NFC").toLocaleLowerCase("ru-RU");
let pickerSequence = 0;

export function createCadDeveloperDirectory(request) {
  const listeners = new Set();
  let snapshot;
  let queued = Promise.resolve();
  let reading = null;

  function run(work) {
    const operation = queued.then(async () => {
      snapshot = await work();
      for (const listener of listeners) listener(snapshot);
      return snapshot;
    });
    queued = operation.catch(() => {});
    return operation;
  }

  function load() {
    if (reading) return reading;
    const operation = run(() => request(endpoint, { method: "GET" })).finally(() => {
      if (reading === operation) reading = null;
    });
    reading = operation;
    return operation;
  }

  function mutate(action, name) {
    reading = null;
    return run(() => request(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, name: name.trim() }),
    }));
  }

  return {
    load,
    remember: name => mutate("remember", name),
    setDefault: name => mutate("set-default", name),
    remove: name => mutate("remove", name),
    subscribe(listener) {
      listeners.add(listener);
      if (snapshot) listener(snapshot);
      return () => listeners.delete(listener);
    },
  };
}

export function mountCadDeveloperPicker(input, { directory, signal }) {
  if (!directory || signal?.aborted) return { commit: async () => input.value.trim() };
  const doc = input.ownerDocument;
  const view = doc.defaultView;
  const id = `cad-developer-list-${++pickerSequence}`;
  const lifecycle = new AbortController();
  const events = { signal: lifecycle.signal };
  const make = (tag, className, text = "") => {
    const node = doc.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  };
  const makeButton = (className, text) => Object.assign(make("button", className, text), { type: "button" });
  const row = make("div", "cad-developer-field");
  const trigger = makeButton("cad-developer-trigger", "");
  trigger.innerHTML = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M4 5h12M4 10h12M4 15h12"/></svg>';
  trigger.title = "Справочник разработчиков";
  trigger.setAttribute("aria-label", trigger.title);
  trigger.setAttribute("aria-haspopup", "listbox");
  trigger.setAttribute("aria-controls", id);
  trigger.setAttribute("aria-expanded", "false");
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-controls", id);
  input.setAttribute("aria-expanded", "false");
  input.autocomplete = "off";
  input.before(row);
  row.append(input, trigger);

  const popup = make("div", "cad-developer-popup");
  popup.hidden = true;
  const nativePopover = typeof popup.showPopover === "function";
  if (nativePopover) popup.setAttribute("popover", "manual");
  const status = make("p", "cad-developer-status");
  status.setAttribute("role", "status");
  const list = make("div", "cad-developer-list");
  list.id = id;
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", "Разработчики");
  list.tabIndex = 0;
  const actions = make("div", "cad-developer-actions");
  const setDefault = makeButton("", "По умолчанию");
  setDefault.title = "Назначить этого разработчика по умолчанию";
  const clearDefault = makeButton("", "Сбросить выбор");
  clearDefault.title = "Убрать разработчика по умолчанию";
  const remove = makeButton("", "Удалить имя");
  remove.title = "Удалить имя из справочника";
  actions.append(setDefault, clearDefault, remove);
  popup.append(status, list, actions);

  let current = { names: [], defaultName: "" };
  let baseline = normalizeName(input.value);
  let edited = false;
  let editVersion = 0;
  let pendingCommit = null;
  let managing = false;
  let busy = false;
  let error = "";
  let shownNames = [];
  let active = -1;

  function placePopup() {
    if (popup.hidden) return;
    const field = row.getBoundingClientRect();
    if (!field.width || !field.height || field.bottom < 0 || field.top > view.innerHeight) {
      closePopup();
      return;
    }
    const margin = 8;
    const gap = 4;
    const width = Math.min(340, Math.max(224, field.width), view.innerWidth - 2 * margin);
    const below = view.innerHeight - field.bottom - margin - gap;
    const above = field.top - margin - gap;
    const upward = below < 220 && above > below;
    popup.style.width = `${width}px`;
    popup.style.left = `${Math.max(margin, Math.min(field.left, view.innerWidth - margin - width))}px`;
    popup.style.maxHeight = `${Math.max(0, Math.min(360, upward ? above : below))}px`;
    popup.style.top = `${upward ? Math.max(margin, field.top - popup.offsetHeight - gap) : field.bottom + gap}px`;
  }

  function closePopup() {
    if (!popup.hidden && nativePopover && popup.matches(":popover-open")) popup.hidePopover();
    popup.hidden = true;
    input.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    list.removeAttribute("aria-activedescendant");
  }

  function openPopup(manage = false) {
    if (!input.isConnected || !input.getClientRects().length) return;
    const changedMode = managing !== manage || popup.hidden;
    managing = manage;
    if (changedMode) active = -1;
    if (popup.hidden) {
      (input.closest("dialog") || doc.body).append(popup);
      popup.hidden = false;
      if (nativePopover) popup.showPopover();
      input.setAttribute("aria-expanded", "true");
      trigger.setAttribute("aria-expanded", "true");
    }
    render();
  }

  function setActive(index, reveal = false) {
    const options = list.children;
    active = index >= 0 && index < options.length ? index : -1;
    for (let i = 0; i < options.length; i++) options[i].setAttribute("aria-selected", String(i === active));
    input.removeAttribute("aria-activedescendant");
    list.removeAttribute("aria-activedescendant");
    updateActions();
    const node = options[active];
    if (!node || popup.hidden) return;
    (managing ? list : input).setAttribute("aria-activedescendant", node.id);
    if (!reveal) return;
    const viewport = list.getBoundingClientRect(), item = node.getBoundingClientRect();
    if (item.top < viewport.top) list.scrollTop += item.top - viewport.top;
    else if (item.bottom > viewport.bottom) list.scrollTop += item.bottom - viewport.bottom;
  }

  function managementName() {
    return shownNames[active] ?? input.value.trim();
  }

  function updateActions() {
    const target = normalizeName(managementName());
    const defaultName = normalizeName(current.defaultName);
    setDefault.disabled = busy || !target || target === defaultName;
    clearDefault.disabled = busy || !defaultName;
    remove.disabled = busy || !current.names.some(name => normalizeName(name) === target);
  }

  function render() {
    if (popup.hidden) return;
    const typed = normalizeName(input.value);
    const previous = shownNames[active];
    shownNames = managing ? current.names : current.names.filter(name => normalizeName(name).includes(typed));
    const defaultName = normalizeName(current.defaultName);
    list.replaceChildren(...shownNames.map((name, index) => {
      const option = makeButton("cad-developer-option", "");
      option.id = `${id}-option-${index}`;
      option.tabIndex = -1;
      option.dataset.index = String(index);
      option.setAttribute("role", "option");
      option.append(make("span", "", name));
      if (normalizeName(name) === defaultName) option.append(make("small", "", "По умолчанию"));
      return option;
    }));
    status.textContent = error || (shownNames.length ? "" : managing ? "Справочник пока пуст." : "Нет совпадений.");
    status.hidden = !status.textContent;
    status.classList.toggle("is-error", Boolean(error));
    actions.hidden = !managing;
    setActive(shownNames.indexOf(previous));
    placePopup();
  }

  function writeValue(name) {
    edited = false;
    baseline = normalizeName(name);
    if (input.value === name) return;
    input.value = name;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function commit() {
    const name = input.value.trim();
    const normalized = normalizeName(name);
    if (edited && name && normalized === baseline) {
      const canonical = current.names.find(value => normalizeName(value) === normalized) ?? name;
      writeValue(canonical);
      return Promise.resolve(canonical);
    }
    if (!edited || !name) {
      edited = false;
      baseline = normalized;
      return Promise.resolve(name);
    }
    if (pendingCommit?.version === editVersion) return pendingCommit.result;
    const version = editVersion;
    const result = directory.remember(name).then(({ names }) => {
      const canonical = names.find(value => normalizeName(value) === normalized) ?? name;
      if (!lifecycle.signal.aborted && version === editVersion && normalizeName(input.value) === normalized) {
        error = "";
        writeValue(canonical);
        render();
        return canonical;
      }
      return input.value.trim();
    }).catch(() => {
      if (!lifecycle.signal.aborted && version === editVersion) {
        error = "Не удалось сохранить имя в справочнике.";
        openPopup(managing && !popup.hidden);
      }
      return input.value.trim();
    }).finally(() => {
      if (pendingCommit?.version === version) pendingCommit = null;
    });
    pendingCommit = { version, result };
    return result;
  }

  function choose(index) {
    const name = shownNames[index];
    if (!name || input.disabled || input.readOnly) return;
    editVersion++;
    error = "";
    writeValue(name);
    if (managing) {
      render();
      setActive(shownNames.indexOf(name));
      list.focus({ preventScroll: true });
    } else {
      closePopup();
      input.focus({ preventScroll: true });
    }
  }

  async function updateDirectory(work, message) {
    if (busy) return;
    const actionFocused = actions.contains(doc.activeElement);
    busy = true;
    error = "";
    render();
    try { await work(); }
    catch { error = message; }
    finally {
      busy = false;
      render();
      if (actionFocused && !popup.hidden && (!popup.contains(doc.activeElement) || doc.activeElement.disabled)) {
        list.focus({ preventScroll: true });
      }
    }
  }

  function refresh() {
    void directory.load().catch(() => {
      if (lifecycle.signal.aborted || error) return;
      error = "Не удалось загрузить справочник разработчиков.";
      render();
    });
  }

  const unsubscribe = directory.subscribe(snapshot => {
    current = snapshot;
    if (error === "Не удалось загрузить справочник разработчиков.") error = "";
    render();
  });
  signal?.addEventListener("abort", () => {
    lifecycle.abort();
    unsubscribe();
    closePopup();
    popup.remove();
  }, { once: true });

  input.addEventListener("focus", refresh, events);
  input.addEventListener("beforeinput", event => {
    if (event.isTrusted && !edited) baseline = normalizeName(input.value);
  }, events);
  input.addEventListener("input", event => {
    if (!event.isTrusted) return;
    edited = true;
    editVersion++;
    active = -1;
    error = "";
    openPopup();
  }, events);
  input.addEventListener("change", () => { void commit(); }, events);
  input.addEventListener("keydown", event => {
    if (event.isComposing) return;
    if (["ArrowDown", "ArrowUp"].includes(event.key) && !event.altKey) {
      event.preventDefault();
      event.stopPropagation();
      if (popup.hidden) openPopup();
      const sign = event.key === "ArrowDown" ? 1 : -1;
      const index = active < 0 && sign < 0 ? shownNames.length - 1 : active + sign;
      setActive(Math.max(0, Math.min(shownNames.length - 1, index)), true);
    } else if (event.key === "Enter" && !input.readOnly && !input.disabled) {
      event.preventDefault();
      event.stopPropagation();
      if (!popup.hidden && active >= 0) choose(active);
      else { closePopup(); void commit(); }
    } else if (event.key === "Escape" && !popup.hidden) {
      event.preventDefault();
      event.stopPropagation();
      closePopup();
    }
  }, events);
  trigger.addEventListener("click", () => {
    if (input.disabled || input.readOnly) return;
    if (!popup.hidden && managing) { closePopup(); trigger.focus({ preventScroll: true }); return; }
    openPopup(true);
    const index = current.names.findIndex(name => normalizeName(name) === normalizeName(input.value));
    setActive(index, true);
    list.focus({ preventScroll: true });
    refresh();
  }, events);
  list.addEventListener("pointerdown", event => { if (event.target.closest("[data-index]")) event.preventDefault(); }, events);
  list.addEventListener("click", event => {
    const option = event.target.closest("[data-index]");
    if (option) choose(Number(option.dataset.index));
  }, events);
  list.addEventListener("keydown", event => {
    if (!["ArrowDown", "ArrowUp", "Home", "End", "Enter", " "].includes(event.key)) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.key === "Enter" || event.key === " ") { choose(active); return; }
    const end = shownNames.length - 1;
    const next = event.key === "Home" ? 0 : event.key === "End" || event.key === "ArrowUp" && active < 0 ? end
      : active + (event.key === "ArrowDown" ? 1 : -1);
    setActive(Math.max(0, Math.min(end, next)), true);
  }, events);
  setDefault.addEventListener("click", () => void updateDirectory(async () => {
    const name = managementName();
    const snapshot = await directory.setDefault(name);
    if (normalizeName(input.value) === normalizeName(name)) writeValue(snapshot.defaultName || name);
  }, "Не удалось назначить разработчика по умолчанию."), events);
  clearDefault.addEventListener("click", () => void updateDirectory(
    () => directory.setDefault(""), "Не удалось сбросить выбор по умолчанию."), events);
  remove.addEventListener("click", () => void updateDirectory(async () => {
    const name = managementName();
    await directory.remove(name);
    if (normalizeName(input.value) === normalizeName(name)) writeValue(input.value);
  }, "Не удалось удалить имя из справочника."), events);
  popup.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    closePopup();
    trigger.focus({ preventScroll: true });
  }, events);
  doc.addEventListener("pointerdown", event => {
    if (!popup.hidden && !popup.contains(event.target) && !row.contains(event.target)) closePopup();
  }, { ...events, capture: true });
  doc.addEventListener("focusin", event => {
    if (!popup.hidden && !popup.contains(event.target) && !row.contains(event.target)) closePopup();
  }, events);
  view.addEventListener("resize", placePopup, events);
  doc.addEventListener("scroll", event => { if (!popup.contains(event.target)) placePopup(); }, { ...events, capture: true });
  doc.addEventListener("wheel", event => {
    if (!popup.hidden && !popup.contains(event.target) && !row.contains(event.target)) closePopup();
  }, { ...events, passive: true });

  return { commit };
}
