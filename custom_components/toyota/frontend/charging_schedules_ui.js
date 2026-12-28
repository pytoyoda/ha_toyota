const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];

export const CARD_STYLES = `
  ha-card { position: relative; padding: 16px; overflow: hidden; }
  .header { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; }
  .title { font-size: 20px; font-weight: 500; }
  .hint { color: var(--secondary-text-color); font-size: 12px; }
  .schedule { border: 1px solid var(--divider-color); border-radius: 12px; padding: 12px; margin: 10px 0; }
  .schedule.inactive { opacity: 0.58; border-style: dashed; }
  .schedule.inactive:not(:has(:disabled)):focus-within, .schedule.inactive:not(:has(:disabled)):hover { opacity: 0.82; }
  .schedule-header { display: flex; justify-content: space-between; align-items: center; }
  .schedule-title { font-weight: 500; }
  .schedule-toggle { display: flex; min-width: 0; flex: 1; align-items: center; gap: 8px; padding: 0; color: var(--primary-text-color); background: transparent; border: 0; font: inherit; text-align: left; cursor: pointer; }
  .schedule-toggle:disabled { cursor: default; opacity: 1; }
  .schedule-summary { overflow: hidden; color: var(--secondary-text-color); font-size: 12px; text-overflow: ellipsis; white-space: nowrap; }
  .schedule-chevron { transition: transform 150ms ease; }
  .schedule-chevron.expanded { transform: rotate(90deg); }
  .row { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-top: 12px; align-items: end; }
  label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--secondary-text-color); }
  .time-picker-button { display: flex; align-items: center; justify-content: space-between; min-height: 38px; padding: 7px 10px; color: var(--primary-text-color); background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: 8px; font: inherit; cursor: pointer; }
  .time-picker-button:disabled { opacity: 0.45; cursor: default; }
  .end-time-heading { display: flex; align-items: center; justify-content: space-between; min-height: 18px; }
  .time-dialog { width: min(380px, calc(100vw - 32px)); padding: 20px; color: var(--primary-text-color); background: var(--card-background-color); border: 0; border-radius: 20px; box-shadow: var(--ha-card-box-shadow, 0 8px 32px rgba(0, 0, 0, 0.53)); }
  .time-dialog::backdrop { background: rgba(0, 0, 0, 0.53); }
  .time-display { display: flex; align-items: baseline; justify-content: center; gap: 5px; margin-bottom: 18px; font-size: 52px; }
  .time-display button { padding: 3px 8px; color: var(--primary-text-color); background: transparent; border: 0; border-radius: 10px; font: inherit; cursor: pointer; }
  .time-display button.active { color: var(--text-primary-color); background: var(--primary-color); }
  .clock { position: relative; width: 280px; height: 280px; margin: auto; border-radius: 50%; background: var(--secondary-background-color); }
  .clock-value { position: absolute; display: grid; place-items: center; width: 36px; height: 36px; padding: 0; color: var(--primary-text-color); background: transparent; border: 0; border-radius: 50%; transform: translate(-50%, -50%); cursor: pointer; }
  .clock-value.selected { color: var(--text-primary-color); background: var(--primary-color); }
  .clock.hour .clock-value.inner { width: 30px; height: 30px; font-size: 12px; }
  .dialog-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 16px; }
  .dialog-actions button { min-height: 38px; padding: 0 14px; color: var(--primary-color); background: transparent; border: 0; border-radius: 18px; font: inherit; cursor: pointer; }
  .enabled { display: flex; align-items: center; gap: 8px; margin-top: 12px; }
  .days { display: grid; grid-template-columns: repeat(7, 1fr); gap: 5px; margin-top: 12px; }
  .day { border: 1px solid var(--divider-color); border-radius: 8px; padding: 7px 2px; text-align: center; cursor: pointer; background: var(--card-background-color); color: var(--primary-text-color); font-size: 12px; }
  .day.selected { color: var(--text-primary-color); background: var(--primary-color); border-color: var(--primary-color); }
  .day:disabled { cursor: default; opacity: 0.65; }
  .day:disabled:hover { background: var(--card-background-color); }
  .day.selected:disabled:hover { background: var(--primary-color); }
  .actions { display: flex; flex-direction: column; gap: 8px; margin-top: 16px; }
  .actions button { display: inline-flex; align-items: center; justify-content: center; gap: 8px; min-height: 40px; padding: 0 16px; border-radius: 20px; font: inherit; font-weight: 500; cursor: pointer; }
  .actions button:disabled { cursor: default; opacity: 0.5; }
  .schedule-add { order: 0; color: var(--primary-color); background: transparent; border: 1px solid var(--divider-color); }
  .schedule-add:not(:disabled):hover { background: var(--secondary-background-color); }
  .schedule-apply { order: 1; color: var(--text-primary-color); background: var(--primary-color); border: 1px solid var(--primary-color); }
  .schedule-apply:disabled:has(ha-spinner) { opacity: 1; }
  .schedule-apply ha-spinner { --ha-spinner-indicator-color: var(--text-primary-color); --ha-spinner-size: 20px; flex: 0 0 20px; }
  .schedule-revert { order: 2; color: var(--primary-text-color); background: transparent; border-color: transparent; align-self: center; min-height: 36px; }
  .schedule-revert:not(:disabled):hover { background: var(--secondary-background-color); }
  ha-switch[disabled], ha-checkbox[disabled] { cursor: default; opacity: 0.65; }
  .limit { display: flex; align-items: center; justify-content: center; gap: 8px; min-height: 40px; color: var(--secondary-text-color); font-size: 13px; }
  .notice { min-height: 20px; margin-top: 8px; color: var(--error-color); font-size: 13px; }
  .empty { padding: 16px; }
  ha-icon-button { color: var(--error-color); }
  ha-icon-button:disabled { cursor: default; opacity: 0.35; }
  @media (max-width: 500px) { .row { grid-template-columns: 1fr; } .days { grid-template-columns: repeat(4, 1fr); } }
`;

function node(tag, className) {
  const result = document.createElement(tag);
  if (className) result.className = className;
  return result;
}

function icon(name) {
  const result = node("ha-icon");
  result.setAttribute("icon", name);
  return result;
}

function actionButton(className, label, iconName) {
  const result = node("button", className);
  result.type = "button";
  if (iconName) result.append(icon(iconName));
  result.append(document.createTextNode(label));
  return result;
}

function dayNames(language) {
  const narrow = new Intl.DateTimeFormat(language, { weekday: "narrow" });
  const long = new Intl.DateTimeFormat(language, { weekday: "long" });
  const monday = new Date(2024, 0, 1);
  return new Map(
    DAYS.map((day, index) => {
      const date = new Date(monday);
      date.setDate(monday.getDate() + index);
      return [day, { short: narrow.format(date), long: long.format(date) }];
    }),
  );
}

function timeButton(value, label, callback, disabled) {
  const button = actionButton("time-picker-button", value, "mdi:clock-outline");
  button.setAttribute("aria-label", label);
  button.disabled = disabled;
  button.addEventListener("click", callback);
  return button;
}

function endTimeControl(schedule, index, text, callbacks, busy) {
  const label = node("label", schedule.end_time === null ? "disabled" : "");
  const heading = node("span", "end-time-heading");
  heading.append(document.createTextNode(text("end_time")));
  const checkbox = node("ha-checkbox");
  checkbox.checked = schedule.end_time !== null;
  checkbox.disabled = busy;
  checkbox.addEventListener("change", () =>
    callbacks.setEndTimeEnabled(index, checkbox.checked),
  );
  heading.append(checkbox);
  label.append(heading);
  label.append(
    timeButton(
      schedule.end_time || "06:00",
      text("set_end_time"),
      () => callbacks.pickTime(index, "end"),
      busy || schedule.end_time === null,
    ),
  );
  return label;
}

function scheduleBody(schedule, index, language, text, callbacks, busy) {
  const body = node("div", "schedule-body");
  const enabled = node("div", "enabled");
  const enabledSwitch = node("ha-switch");
  enabledSwitch.checked = schedule.enabled;
  enabledSwitch.disabled = busy;
  enabledSwitch.addEventListener("change", () =>
    callbacks.setEnabled(index, enabledSwitch.checked),
  );
  enabled.append(enabledSwitch, document.createTextNode(text("enabled")));
  body.append(enabled);

  const row = node("div", "row");
  const start = node("label");
  start.append(document.createTextNode(text("start_time")));
  start.append(
    timeButton(
      schedule.start_time || "00:00",
      text("set_start_time"),
      () => callbacks.pickTime(index, "start"),
      busy,
    ),
  );
  row.append(start, endTimeControl(schedule, index, text, callbacks, busy));
  body.append(row);

  const hint = node("div", "hint");
  hint.textContent = text("active_days");
  body.append(hint);
  const days = node("div", "days");
  const names = dayNames(language);
  for (const day of DAYS) {
    const name = names.get(day);
    const dayButton = node("button", "day");
    dayButton.type = "button";
    dayButton.disabled = busy;
    dayButton.textContent = name.short;
    dayButton.title = name.long;
    dayButton.setAttribute("aria-label", name.long);
    if (schedule.days.includes(day)) dayButton.classList.add("selected");
    dayButton.addEventListener("click", () => callbacks.toggleDay(index, day));
    days.append(dayButton);
  }
  body.append(days);
  return body;
}

export function scheduleElement(
  schedule,
  index,
  collapsed,
  language,
  text,
  callbacks,
  busy,
) {
  const wrapper = node("div", `schedule${schedule.enabled ? "" : " inactive"}`);
  const header = node("div", "schedule-header");
  const toggle = actionButton("schedule-toggle", "", null);
  toggle.disabled = busy;
  toggle.setAttribute("aria-expanded", String(!collapsed));
  const chevron = icon("mdi:chevron-right");
  chevron.classList.add("schedule-chevron");
  if (!collapsed) chevron.classList.add("expanded");
  toggle.append(chevron);
  const titleGroup = node("span");
  const title = node("span", "schedule-title");
  title.textContent = schedule.id
    ? `${text("schedule")} ${schedule.id}`
    : text("new_schedule");
  titleGroup.append(title);
  if (collapsed) {
    const summary = node("div", "schedule-summary");
    summary.textContent = schedule.end_time
      ? `${schedule.start_time}–${schedule.end_time}`
      : schedule.start_time;
    titleGroup.append(summary);
  }
  toggle.append(titleGroup);
  toggle.addEventListener("click", () => callbacks.toggleCollapsed(index));
  const remove = node("ha-icon-button");
  remove.disabled = busy;
  remove.title = text("delete_schedule");
  remove.append(icon("mdi:delete"));
  remove.addEventListener("click", () => callbacks.remove(index));
  header.append(toggle, remove);
  wrapper.append(header);
  const body = scheduleBody(schedule, index, language, text, callbacks, busy);
  body.hidden = collapsed;
  wrapper.append(body);
  return wrapper;
}

export function shellElement({ title, atLimit, dirty, busy, saving, text }) {
  const card = node("ha-card");
  const header = node("div", "header");
  const heading = node("div", "title");
  heading.textContent = title;
  header.append(heading);
  card.append(header);
  const schedules = node("div", "schedules");
  card.append(schedules);
  const actionElements = actionElementsFor({
    atLimit,
    dirty,
    busy,
    saving,
    text,
  });
  card.append(actionElements.container);
  const notice = node("div", "notice");
  notice.setAttribute("role", "status");
  card.append(notice);
  const style = node("style");
  style.textContent = CARD_STYLES;
  return {
    card,
    schedules,
    add: actionElements.add,
    apply: actionElements.apply,
    revert: actionElements.revert,
    notice,
    style,
  };
}

function actionElementsFor({ atLimit, dirty, busy, saving, text }) {
  const container = node("div", "actions");
  const add = atLimit
    ? node("div", "limit")
    : actionButton("schedule-add", text("add_schedule"), "mdi:plus");
  if (atLimit) {
    add.append(
      icon("mdi:information-outline"),
      document.createTextNode(text("max_schedules")),
    );
  } else {
    add.disabled = busy;
  }
  const apply = actionButton("schedule-apply", "");
  if (busy) {
    const progress = node("ha-spinner");
    progress.setAttribute("active", "");
    apply.append(
      progress,
      document.createTextNode(saving ? text("applying") : text("syncing")),
    );
  } else {
    apply.append(document.createTextNode(text("apply_changes")));
  }
  apply.disabled = busy || !dirty;
  const revert = actionButton(
    "schedule-revert",
    text("revert_changes"),
    "mdi:restore",
  );
  revert.disabled = busy || !dirty;
  container.append(add, apply, revert);
  return { container, add, apply, revert };
}

export function emptyElement(message) {
  const card = node("ha-card");
  const empty = node("div", "empty");
  empty.textContent = message;
  card.append(empty);
  return card;
}

export function openTimePicker(time, labels, onConfirm, onClose) {
  const dialog = node("dialog", "time-dialog");
  const style = node("style");
  style.textContent = CARD_STYLES;
  const state = { hour: time.slice(0, 2), minute: time.slice(3), mode: "hour" };
  const redraw = () => {
    dialog.replaceChildren(
      style,
      ...timePickerChildren(state, labels, dialog, redraw),
    );
  };
  redraw();
  dialog.addEventListener("close", () => {
    const confirmed = dialog.returnValue === "confirm";
    dialog.remove();
    onClose();
    if (confirmed) onConfirm(`${state.hour}:${state.minute}`);
  });
  document.body.append(dialog);
  dialog.showModal();
  return () => {
    if (dialog.open) dialog.close("cancel");
    else dialog.remove();
  };
}

function timePickerChildren(state, labels, dialog, redraw) {
  const display = node("div", "time-display");
  const hour = node("button", state.mode === "hour" ? "active" : "");
  const minute = node("button", state.mode === "minute" ? "active" : "");
  hour.type = "button";
  minute.type = "button";
  hour.textContent = state.hour;
  minute.textContent = state.minute;
  hour.addEventListener("click", () => {
    state.mode = "hour";
    redraw();
  });
  minute.addEventListener("click", () => {
    state.mode = "minute";
    redraw();
  });
  display.append(hour, document.createTextNode(":"), minute);
  const clock = clockElement(state, redraw);
  const footer = node("div", "dialog-actions");
  const cancel = actionButton("time-cancel", labels("cancel"));
  const confirm = actionButton("time-confirm", labels("set_time"));
  cancel.addEventListener("click", () => dialog.close("cancel"));
  confirm.addEventListener("click", () => dialog.close("confirm"));
  footer.append(cancel, confirm);
  return [display, clock, footer];
}

function clockElement(state, redraw) {
  const clock = node("div", `clock ${state.mode}`);
  const values =
    state.mode === "hour"
      ? Array.from({ length: 24 }, (_, value) => String(value).padStart(2, "0"))
      : Array.from({ length: 12 }, (_, value) =>
          String(value * 5).padStart(2, "0"),
        );
  values.forEach((value, index) => {
    const inner = state.mode === "hour" && index >= 12;
    const position = state.mode === "hour" ? index % 12 : index;
    const angle = ((position / 12) * 360 - 90) * (Math.PI / 180);
    const radius = inner ? 31 : 43;
    const button = node(
      "button",
      `clock-value${inner ? " inner" : ""}${value === (state.mode === "hour" ? state.hour : state.minute) ? " selected" : ""}`,
    );
    button.type = "button";
    button.textContent = value;
    button.style.left = `${50 + Math.cos(angle) * radius}%`;
    button.style.top = `${50 + Math.sin(angle) * radius}%`;
    button.addEventListener("click", () => {
      if (state.mode === "hour") {
        state.hour = value;
        state.mode = "minute";
      } else {
        state.minute = value;
      }
      redraw();
    });
    clock.append(button);
  });
  return clock;
}
