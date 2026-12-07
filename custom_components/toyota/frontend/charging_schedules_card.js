class ToyotaChargingSchedulesCard extends HTMLElement {
  static getStubConfig() {
    return { entity: "sensor.your_vehicle_charging_schedules" };
  }

  static async getConfigElement() {
    return new ToyotaChargingSchedulesCardEditor();
  }

  setConfig(config) {
    if (!config.entity) {
      throw new Error(this._text("select_sensor"));
    }
    this._config = config;
  }

  set hass(hass) {
    this._hass = hass;
    this._loadTranslations();
    this._checkPendingSync();
    this._render();
  }

  getCardSize() {
    return 8;
  }

  _render() {
    if (!this._hass || !this._config) return;
    const state = this._hass.states[this._config.entity];
    if (!state) {
      this.innerHTML = `<ha-card><div class="empty">${this._text("entity_not_found")}</div></ha-card>`;
      return;
    }
    if (!this._draft) {
      const reported = state.attributes.schedules || [];
      this._source = structuredClone(reported);
      this._draft = structuredClone(reported);
    }
    const atLimit = this._draft.length >= 5;
    const dirty = JSON.stringify(this._draft) !== JSON.stringify(this._source);
    const busy = this._saving || this._syncing;
    this.innerHTML = `
      <ha-card>
        <div class="header">
          <div class="title">${this._escape(state.attributes.friendly_name || this._text("title"))}</div>
        </div>
        <div class="schedules"></div>
        <div class="actions">
          ${
            atLimit
              ? `<div class="limit"><ha-icon icon="mdi:information-outline"></ha-icon><span>${this._text("max_schedules")}</span></div>`
              : `<button type="button" class="schedule-add" ${busy ? "disabled" : ""}><ha-icon icon="mdi:plus"></ha-icon><span>${this._text("add_schedule")}</span></button>`
          }
          <button type="button" class="schedule-apply" ${busy || !dirty ? "disabled" : ""}>
            ${this._saving ? this._text("applying") : this._text("apply_changes")}
          </button>
          <button type="button" class="schedule-revert" ${busy || !dirty ? "disabled" : ""}>
            <ha-icon icon="mdi:restore"></ha-icon>
            <span>${this._text("revert_changes")}</span>
          </button>
        </div>
        <div class="notice" role="status"></div>
        ${busy ? `<div class="sync-overlay"><ha-circular-progress active></ha-circular-progress><span>${this._saving ? this._text("applying") : this._text("syncing")}</span></div>` : ""}
      </ha-card>
      ${this._clockMarkup()}
      <style>
        ha-card { position: relative; padding: 16px; overflow: hidden; }
        .header { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; }
        .title { font-size: 20px; font-weight: 500; }
        .hint { color: var(--secondary-text-color); font-size: 12px; }
        .schedule { border: 1px solid var(--divider-color); border-radius: 12px; padding: 12px; margin: 10px 0; }
        .schedule.inactive { opacity: 0.58; border-style: dashed; }
        .schedule.inactive:focus-within, .schedule.inactive:hover { opacity: 0.82; }
        .schedule-header { display: flex; justify-content: space-between; align-items: center; }
        .schedule-title { font-weight: 500; }
        .schedule-toggle { display: flex; min-width: 0; flex: 1; align-items: center; gap: 8px; padding: 0; color: var(--primary-text-color); background: transparent; border: 0; font: inherit; text-align: left; cursor: pointer; }
        .schedule-summary { overflow: hidden; color: var(--secondary-text-color); font-size: 12px; text-overflow: ellipsis; white-space: nowrap; }
        .schedule-chevron { transition: transform 150ms ease; }
        .schedule-chevron.expanded { transform: rotate(90deg); }
        .row { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-top: 12px; align-items: end; }
        label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--secondary-text-color); }
        .time-picker-button { display: flex; align-items: center; justify-content: space-between; min-height: 38px; padding: 7px 10px; color: var(--primary-text-color); background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: 8px; font: inherit; cursor: pointer; }
        .time-picker-button:disabled { opacity: 0.45; cursor: default; }
        .end-time-heading { display: flex; align-items: center; justify-content: space-between; min-height: 18px; }
        .time-dialog { width: min(380px, calc(100vw - 32px)); padding: 20px; color: var(--primary-text-color); background: var(--card-background-color); border: 0; border-radius: 20px; box-shadow: var(--ha-card-box-shadow, 0 8px 32px #0008); }
        .time-dialog::backdrop { background: #0008; }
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
        .actions { display: flex; flex-direction: column; gap: 8px; margin-top: 16px; }
        .actions button { display: inline-flex; align-items: center; justify-content: center; gap: 8px; min-height: 40px; padding: 0 16px; border-radius: 20px; font: inherit; font-weight: 500; cursor: pointer; }
        .actions button:disabled { cursor: default; opacity: 0.5; }
        .actions .schedule-add { order: 0; color: var(--primary-color); background: transparent; border: 1px solid var(--divider-color); }
        .actions .schedule-add:hover { background: var(--secondary-background-color); }
        .actions .schedule-apply { order: 1; color: var(--text-primary-color); background: var(--primary-color); border: 1px solid var(--primary-color); }
        .actions .schedule-revert { order: 2; color: var(--primary-text-color); background: transparent; border-color: transparent; align-self: center; min-height: 36px; }
        .actions .schedule-revert:hover { background: var(--secondary-background-color); }
        .limit { display: flex; align-items: center; justify-content: center; gap: 8px; min-height: 40px; color: var(--secondary-text-color); font-size: 13px; }
        .notice { min-height: 20px; margin-top: 8px; color: var(--error-color); font-size: 13px; }
        .sync-overlay { position: absolute; inset: 0; z-index: 2; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 12px; color: var(--primary-text-color); background: color-mix(in srgb, var(--card-background-color) 88%, transparent); pointer-events: all; }
        .empty { padding: 16px; }
        ha-icon-button { color: var(--error-color); }
        @media (max-width: 500px) { .row { grid-template-columns: 1fr; } .days { grid-template-columns: repeat(4, 1fr); } }
      </style>
    `;
    const container = this.querySelector(".schedules");
    container.innerHTML = this._draft
      .map((schedule, index) => this._scheduleMarkup(schedule, index))
      .join("");
    this.querySelector(".schedule-add")?.addEventListener("click", () =>
      this._add(),
    );
    this.querySelector(".schedule-revert")?.addEventListener("click", () => {
      this._draft = structuredClone(this._source);
      this._collapsedSchedules = undefined;
      this._error = null;
      this._render();
    });
    this.querySelector(".schedule-apply")?.addEventListener("click", () =>
      this._save(),
    );
    container.querySelectorAll(".delete").forEach((button) => {
      button.addEventListener("click", () => {
        if (busy) return;
        this._draft.splice(Number(button.dataset.index), 1);
        this._render();
      });
    });
    container.querySelectorAll(".schedule-toggle").forEach((button) => {
      button.addEventListener("click", () => {
        if (busy) return;
        this._collapsedSchedules ??= new Set();
        const index = Number(button.dataset.index);
        if (this._collapsedSchedules.has(index)) {
          this._collapsedSchedules.delete(index);
        } else {
          this._collapsedSchedules.add(index);
        }
        this._render();
      });
    });
    container.querySelectorAll("[data-field]").forEach((input) => {
      if (busy) input.setAttribute("disabled", "");
      input.addEventListener("change", () => {
        if (busy) return;
        const schedule = this._draft[Number(input.dataset.index)];
        const field = input.dataset.field;
        schedule[field] =
          field === "enabled" || field === "has_end_time"
            ? input.checked
            : input.value;
        if (field === "has_end_time") {
          schedule.end_time = input.checked
            ? schedule.end_time || "06:00"
            : null;
        }
        this._render();
      });
    });
    container.querySelectorAll(".time-picker-button").forEach((button) => {
      button.addEventListener("click", () =>
        busy
          ? null
          : this._openTimePicker(
              Number(button.dataset.index),
              button.dataset.field,
            ),
      );
    });
    container.querySelectorAll(".day").forEach((button) => {
      if (busy) button.disabled = true;
      button.addEventListener("click", () => {
        if (busy) return;
        const schedule = this._draft[Number(button.dataset.index)];
        const day = button.dataset.day;
        if (schedule.days.includes(day)) {
          if (schedule.days.length === 1)
            return this._showNotice(this._text("select_weekday"));
          schedule.days = schedule.days.filter((item) => item !== day);
        } else {
          schedule.days.push(day);
        }
        this._render();
      });
    });
    if (this._timePicker) {
      const dialog = this.querySelector(".time-dialog");
      dialog?.showModal();
      dialog?.addEventListener("cancel", () => {
        this._timePicker = null;
      });
      this.querySelectorAll(".clock-value").forEach((button) => {
        button.addEventListener("click", () => {
          this._timePicker[this._timePicker.mode] = button.dataset.value;
          if (this._timePicker.mode === "hour")
            this._timePicker.mode = "minute";
          this._render();
        });
      });
      this.querySelectorAll("[data-time-mode]").forEach((button) => {
        button.addEventListener("click", () => {
          this._timePicker.mode = button.dataset.timeMode;
          this._render();
        });
      });
      this.querySelector(".time-cancel")?.addEventListener("click", () => {
        this._timePicker = null;
        this._render();
      });
      this.querySelector(".time-confirm")?.addEventListener("click", () => {
        const { index, field, hour, minute } = this._timePicker;
        this._draft[index][field] = `${hour}:${minute}`;
        this._timePicker = null;
        this._render();
      });
    }
  }

  _scheduleMarkup(schedule, index) {
    const days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
    const dayNames = this._dayNames();
    this._collapsedSchedules ??= new Set(
      this._draft
        .map((item, itemIndex) => (item.id === undefined ? null : itemIndex))
        .filter((itemIndex) => itemIndex !== null),
    );
    const collapsed = this._collapsedSchedules.has(index);
    const summary = schedule.end_time
      ? `${schedule.start_time}–${schedule.end_time}`
      : schedule.start_time;
    return `
      <div class="schedule ${schedule.enabled ? "" : "inactive"}">
        <div class="schedule-header">
          <button type="button" class="schedule-toggle" data-index="${index}" aria-expanded="${!collapsed}">
            <ha-icon class="schedule-chevron ${collapsed ? "" : "expanded"}" icon="mdi:chevron-right"></ha-icon>
            <span>
              <span class="schedule-title">${schedule.id ? `${this._text("schedule")} ${schedule.id}` : this._text("new_schedule")}</span>
              ${collapsed ? `<div class="schedule-summary">${this._escape(summary)}</div>` : ""}
            </span>
          </button>
          <ha-icon-button class="delete" data-index="${index}" title="${this._text("delete_schedule")}"><ha-icon icon="mdi:delete"></ha-icon></ha-icon-button>
        </div>
        <div class="schedule-body" ${collapsed ? "hidden" : ""}>
          <div class="enabled">
            <ha-switch data-index="${index}" data-field="enabled" ${schedule.enabled ? "checked" : ""}></ha-switch>
            <span>${this._text("enabled")}</span>
          </div>
          <div class="row">
            <label>${this._text("start_time")}
              <button type="button" class="time-picker-button" data-index="${index}" data-field="start_time" aria-label="${this._text("set_start_time")}">
                ${this._escape(schedule.start_time || "00:00")} <ha-icon icon="mdi:clock-outline"></ha-icon>
              </button>
            </label>
            <label class="end-time ${schedule.end_time === null ? "disabled" : ""}">
              <span class="end-time-heading">
                <span>${this._text("end_time")}</span>
                <ha-checkbox data-index="${index}" data-field="has_end_time" ${schedule.end_time !== null ? "checked" : ""}></ha-checkbox>
              </span>
              <button type="button" class="time-picker-button" data-index="${index}" data-field="end_time" aria-label="${this._text("set_end_time")}" ${schedule.end_time === null ? "disabled" : ""}>
                ${this._escape(schedule.end_time || "06:00")} <ha-icon icon="mdi:clock-outline"></ha-icon>
              </button>
            </label>
          </div>
          <div class="hint">${this._text("active_days")}</div>
          <div class="days">${days.map((day) => `<button class="day ${schedule.days.includes(day) ? "selected" : ""}" data-index="${index}" data-day="${day}" title="${dayNames[day].long}" aria-label="${dayNames[day].long}">${dayNames[day].short}</button>`).join("")}</div>
        </div>
      </div>
    `;
  }

  _add() {
    if (this._saving || this._syncing || this._draft.length >= 5) return;
    this._draft.push({
      enabled: false,
      type: "startOnly",
      start_time: "00:00",
      end_time: null,
      days: ["mon", "tue", "wed", "thu", "fri"],
    });
    this._collapsedSchedules?.delete(this._draft.length - 1);
    this._render();
  }

  _openTimePicker(index, field) {
    const [hour, minute] = this._draft[index][field].split(":");
    this._timePicker = { index, field, hour, minute, mode: "hour" };
    this._render();
  }

  _clockMarkup() {
    if (!this._timePicker) return "";
    const { hour, minute, mode } = this._timePicker;
    const values =
      mode === "hour"
        ? Array.from({ length: 24 }, (_, value) =>
            String(value).padStart(2, "0"),
          )
        : Array.from({ length: 12 }, (_, value) =>
            String(value * 5).padStart(2, "0"),
          );
    const clock = values
      .map((value, index) => {
        const count = 12;
        const inner = mode === "hour" && index >= 12;
        const radius = inner ? 31 : 43;
        const position = mode === "hour" ? index % 12 : index;
        const angle = ((position / count) * 360 - 90) * (Math.PI / 180);
        const x = 50 + Math.cos(angle) * radius;
        const y = 50 + Math.sin(angle) * radius;
        const selected = value === (mode === "hour" ? hour : minute);
        return `<button type="button" class="clock-value ${inner ? "inner" : ""} ${selected ? "selected" : ""}" data-value="${value}" style="left:${x}%;top:${y}%">${value}</button>`;
      })
      .join("");
    return `
      <dialog class="time-dialog">
        <div class="time-display">
          <button type="button" class="${mode === "hour" ? "active" : ""}" data-time-mode="hour">${hour}</button>
          <span>:</span>
          <button type="button" class="${mode === "minute" ? "active" : ""}" data-time-mode="minute">${minute}</button>
        </div>
        <div class="clock ${mode}">${clock}</div>
        <div class="dialog-actions">
          <button type="button" class="time-cancel">${this._text("cancel")}</button>
          <button type="button" class="time-confirm">${this._text("set_time")}</button>
        </div>
      </dialog>
    `;
  }

  async _save() {
    this._error = null;
    this._saving = true;
    this._render();
    const schedules = this._draft.map((schedule) => ({
      ...(schedule.id === undefined ? {} : { schedule_id: schedule.id }),
      enabled: Boolean(schedule.enabled),
      days: schedule.days,
      start_time: schedule.start_time,
      ...(schedule.end_time !== null ? { end_time: schedule.end_time } : {}),
    }));
    const expected = structuredClone(this._draft);
    try {
      await this._hass.callService("toyota", "apply_charging_schedules", {
        entity_id: this._config.entity,
        schedules,
      });
      this._source = structuredClone(expected);
      this._draft = expected;
      this._beginPendingSync(expected);
    } catch (error) {
      this._error = error.message || this._text("rejected");
      this._source = structuredClone(expected);
      this._draft = expected;
      this._beginPendingSync(expected);
    } finally {
      this._saving = false;
      this._render();
      if (this._error) this._showNotice(this._error);
    }
  }

  _beginPendingSync(expected) {
    clearTimeout(this._syncTimeout);
    this._pendingSignature = this._scheduleSignature(expected);
    this._syncing = true;
    this._syncTimeout = setTimeout(() => {
      this._syncing = false;
      this._pendingSignature = null;
      this._draft = null;
      this._collapsedSchedules = undefined;
      this._render();
    }, 30000);
    this._checkPendingSync();
  }

  _checkPendingSync() {
    if (!this._syncing || !this._pendingSignature || !this._config) return;
    const state = this._hass.states[this._config.entity];
    if (
      state &&
      this._scheduleSignature(state.attributes.schedules || []) ===
        this._pendingSignature
    ) {
      clearTimeout(this._syncTimeout);
      this._syncing = false;
      this._pendingSignature = null;
      this._source = structuredClone(state.attributes.schedules || []);
      this._draft = structuredClone(state.attributes.schedules || []);
    }
  }

  _scheduleSignature(schedules) {
    return JSON.stringify(
      schedules
        .map((schedule) => ({
          enabled: Boolean(schedule.enabled),
          end_time: schedule.end_time || null,
          start_time: schedule.start_time,
          days: [...(schedule.days || [])].sort(),
        }))
        .sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b))),
    );
  }

  _showNotice(message) {
    const notice = this.querySelector(".notice");
    if (notice) notice.textContent = message;
  }

  async _loadTranslations() {
    const language = this._hass?.language;
    if (!language || language === this._translationLanguage) return;
    this._translationLanguage = language;
    try {
      const result = await this._hass.callWS({
        type: "frontend/get_translations",
        language,
        category: "selector",
        integration: ["toyota"],
      });
      this._translations = result.resources || result;
      const registration = window.customCards?.find(
        (card) => card.type === "toyota-charging-schedules-card",
      );
      if (registration) {
        registration.name = this._text("title");
        registration.description = this._text("description");
      }
      this._render();
    } catch (error) {
      this._translationLanguage = undefined;
      console.error(
        "Unable to load Toyota charging schedule translations",
        error,
      );
    }
  }

  _text(key) {
    const fallback = {
      title: "Charging schedules",
      description: "Edit all charging schedules for a Toyota vehicle",
      entity_not_found: "Entity not found",
      max_schedules: "Maximum of 5 schedules reached",
      add_schedule: "Add schedule",
      apply_changes: "Apply changes",
      applying: "Applying…",
      revert_changes: "Revert changes",
      schedule: "Schedule",
      new_schedule: "New schedule",
      delete_schedule: "Delete schedule",
      enabled: "Enabled",
      start_time: "Start time",
      end_time: "End time",
      active_days: "Active days",
      set_start_time: "Set start time",
      set_end_time: "Set end time",
      cancel: "Cancel",
      set_time: "Set time",
      select_weekday: "Select at least one weekday",
      rejected: "Toyota rejected the schedule update",
      select_sensor: "Select a charging schedules sensor",
      syncing: "Syncing schedules with vehicle…",
    };
    return (
      this._translations?.[
        `component.toyota.selector.charging_schedules_card.options.${key}`
      ] ||
      fallback[key] ||
      key
    );
  }

  _dayNames() {
    const language = this._hass?.language || "en";
    const shortFormatter = new Intl.DateTimeFormat(language, {
      weekday: "narrow",
    });
    const longFormatter = new Intl.DateTimeFormat(language, {
      weekday: "long",
    });
    const monday = new Date(2024, 0, 1);
    return Object.fromEntries(
      ["mon", "tue", "wed", "thu", "fri", "sat", "sun"].map((day, index) => {
        const date = new Date(monday);
        date.setDate(monday.getDate() + index);
        return [
          day,
          {
            short: shortFormatter.format(date),
            long: longFormatter.format(date),
          },
        ];
      }),
    );
  }

  _escape(value) {
    return String(value).replace(
      /[&<>"']/g,
      (char) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#039;",
        })[char],
    );
  }
}

class ToyotaChargingSchedulesCardEditor extends HTMLElement {
  setConfig(config) {
    this._config = config;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._loadTranslations();
    this._render();
  }

  _render() {
    if (!this._hass || !this._config) return;
    this.innerHTML = `
      <ha-entity-picker
        label="${this._text("select_sensor")}"
        allow-custom-entity>
      </ha-entity-picker>
    `;
    const picker = this.querySelector("ha-entity-picker");
    picker.hass = this._hass;
    picker.includeDomains = ["sensor"];
    picker.value = this._config.entity;
    picker.addEventListener("value-changed", (event) => {
      const value = event.detail.value;
      this._config = { ...this._config, entity: value };
      this.dispatchEvent(
        new CustomEvent("config-changed", {
          detail: { config: this._config },
          bubbles: true,
          composed: true,
        }),
      );
    });
  }

  _text(key) {
    return (
      this._translations?.[
        `component.toyota.selector.charging_schedules_card.options.${key}`
      ] || "Select a charging schedules sensor"
    );
  }

  async _loadTranslations() {
    const language = this._hass?.language;
    if (!language || language === this._translationLanguage) return;
    this._translationLanguage = language;
    try {
      const result = await this._hass.callWS({
        type: "frontend/get_translations",
        language,
        category: "selector",
        integration: ["toyota"],
      });
      this._translations = result.resources || result;
      this._render();
    } catch (error) {
      this._translationLanguage = undefined;
      console.error(
        "Unable to load Toyota charging schedule translations",
        error,
      );
    }
  }
}

customElements.define(
  "toyota-charging-schedules-card",
  ToyotaChargingSchedulesCard,
);
customElements.define(
  "toyota-charging-schedules-card-editor",
  ToyotaChargingSchedulesCardEditor,
);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "toyota-charging-schedules-card",
  name: "Toyota charging schedules",
  description: "Edit all charging schedules for a Toyota vehicle",
});
