import {
  emptyElement,
  openTimePicker,
  scheduleElement,
  shellElement,
} from "./charging_schedules_ui.js?v=0775db";

const FALLBACK = new Map([
  ["title", "Charging schedules"],
  ["description", "Edit all charging schedules for a Toyota vehicle"],
  ["entity_not_found", "Entity not found"],
  ["max_schedules", "Maximum of 5 schedules reached"],
  ["add_schedule", "Add schedule"],
  ["apply_changes", "Apply changes"],
  ["applying", "Applying…"],
  ["revert_changes", "Revert changes"],
  ["schedule", "Schedule"],
  ["new_schedule", "New schedule"],
  ["delete_schedule", "Delete schedule"],
  ["enabled", "Enabled"],
  ["start_time", "Start time"],
  ["end_time", "End time"],
  ["active_days", "Active days"],
  ["set_start_time", "Set start time"],
  ["set_end_time", "Set end time"],
  ["cancel", "Cancel"],
  ["set_time", "Set time"],
  ["select_weekday", "Select at least one weekday"],
  ["rejected", "Toyota rejected the schedule update"],
  ["select_sensor", "Select a charging schedules sensor"],
  ["syncing", "Syncing schedules with vehicle…"],
]);

function translationText(target, key) {
  return (
    target._translations?.get(
      `component.toyota.selector.charging_schedules_card.options.${key}`,
    ) ||
    FALLBACK.get(key) ||
    key
  );
}

async function loadTranslations(target) {
  const language = target._hass?.language;
  if (!language || language === target._translationLanguage) return false;
  target._translationLanguage = language;
  try {
    const result = await target._hass.callWS({
      type: "frontend/get_translations",
      language,
      category: "selector",
      integration: ["toyota"],
    });
    target._translations = new Map(Object.entries(result.resources || result));
    return true;
  } catch (error) {
    target._translationLanguage = undefined;
    console.error(
      "Unable to load Toyota charging schedule translations",
      error,
    );
    return false;
  }
}

class ToyotaChargingSchedulesCard extends HTMLElement {
  disconnectedCallback() {
    this._pickerDispose?.();
    this._pickerDispose = undefined;
  }

  static getStubConfig() {
    return { entity: "sensor.your_vehicle_charging_schedules" };
  }

  static async getConfigElement() {
    return new ToyotaChargingSchedulesCardEditor();
  }

  setConfig(config) {
    if (!config.entity) throw new Error(this._text("select_sensor"));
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
    const state = this._prepareRender();
    if (!state) return;
    const shell = shellElement({
      title: state.attributes.friendly_name || this._text("title"),
      atLimit: this._draft.length >= 5,
      dirty: JSON.stringify(this._draft) !== JSON.stringify(this._source),
      busy: this._saving || this._syncing,
      saving: this._saving,
      text: (key) => this._text(key),
    });
    this._appendSchedules(shell.schedules);
    shell.add?.addEventListener("click", () => this._add());
    shell.apply.addEventListener("click", () => this._save());
    shell.revert.addEventListener("click", () => this._revert());
    this.replaceChildren(shell.card, shell.style);
    if (this._error && shell.notice) shell.notice.textContent = this._error;
  }

  _prepareRender() {
    if (!this._hass || !this._config) return null;
    const state = this._hass.states[this._config.entity];
    if (state) this._ensureDraft(state);
    if (!state || !this._draft) {
      this.replaceChildren(emptyElement(this._text("entity_not_found")));
      return null;
    }
    return state;
  }

  _ensureDraft(state) {
    const reported = state.attributes.schedules;
    if (!Array.isArray(reported)) return;
    if (this._isBusy() || this._pickerDispose) return;
    if (
      this._draft &&
      JSON.stringify(this._draft) !== JSON.stringify(this._source)
    )
      return;
    this._source = structuredClone(reported);
    this._draft = structuredClone(reported);
  }

  _appendSchedules(container) {
    this._collapsedSchedules ??= new Set(
      this._draft
        .map((item, index) => (item.id === undefined ? null : index))
        .filter((index) => index !== null),
    );
    const callbacks = {
      toggleCollapsed: (index) => this._toggleCollapsed(index),
      remove: (index) => this._remove(index),
      setEnabled: (index, enabled) => this._setEnabled(index, enabled),
      setEndTimeEnabled: (index, enabled) =>
        this._setEndTimeEnabled(index, enabled),
      pickTime: (index, field) => this._pickTime(index, field),
      toggleDay: (index, day) => this._toggleDay(index, day),
    };
    this._draft.forEach((schedule, index) => {
      container.append(
        scheduleElement(
          schedule,
          index,
          this._collapsedSchedules.has(index),
          this._hass.language || "en",
          (key) => this._text(key),
          callbacks,
          this._isBusy(),
        ),
      );
    });
  }

  _isBusy() {
    return Boolean(this._saving || this._syncing);
  }

  _toggleCollapsed(index) {
    if (this._isBusy()) return;
    if (this._collapsedSchedules.has(index)) {
      this._collapsedSchedules.delete(index);
    } else {
      this._collapsedSchedules.add(index);
    }
    this._render();
  }

  _remove(index) {
    if (this._isBusy()) return;
    this._draft.splice(index, 1);
    this._render();
  }

  _setEnabled(index, enabled) {
    if (this._isBusy()) return;
    const schedule = this._draft.at(index);
    if (schedule) schedule.enabled = enabled;
    this._render();
  }

  _setEndTimeEnabled(index, enabled) {
    if (this._isBusy()) return;
    const schedule = this._draft.at(index);
    if (schedule)
      schedule.end_time = enabled ? schedule.end_time || "06:00" : null;
    this._render();
  }

  _pickTime(index, field) {
    if (this._isBusy()) return;
    const schedule = this._draft.at(index);
    if (!schedule) return;
    const time =
      field === "start" ? schedule.start_time : schedule.end_time || "06:00";
    this._pickerDispose = openTimePicker(
      time,
      (key) => this._text(key),
      (value) => {
        const target = this._draft?.at(index);
        if (!target) return;
        if (field === "start") target.start_time = value;
        else target.end_time = value;
        this._render();
      },
      () => {
        this._pickerDispose = undefined;
      },
    );
  }

  _toggleDay(index, day) {
    if (this._isBusy()) return;
    const schedule = this._draft.at(index);
    if (!schedule) return;
    if (schedule.days.includes(day)) {
      if (schedule.days.length === 1) {
        this._error = this._text("select_weekday");
        this._render();
        return;
      }
      schedule.days = schedule.days.filter((item) => item !== day);
    } else {
      schedule.days.push(day);
    }
    this._error = null;
    this._render();
  }

  _add() {
    if (this._isBusy() || this._draft.length >= 5) return;
    this._draft.push({
      enabled: false,
      start_time: "00:00",
      end_time: null,
      days: ["mon", "tue", "wed", "thu", "fri"],
    });
    this._collapsedSchedules?.delete(this._draft.length - 1);
    this._render();
  }

  _revert() {
    if (this._isBusy()) return;
    this._draft = structuredClone(this._source);
    this._collapsedSchedules = undefined;
    this._error = null;
    this._render();
  }

  async _save() {
    if (this._isBusy()) return;
    this._error = null;
    this._saving = true;
    this._render();
    const expected = structuredClone(this._draft);
    try {
      await this._hass.callService("toyota", "apply_charging_schedules", {
        entity_id: this._config.entity,
        schedules: this._serviceSchedules(expected),
        expected_schedules: this._serviceSchedules(this._source),
      });
    } catch (error) {
      this._error = error.message || this._text("rejected");
      this._saving = false;
      this._render();
      return;
    }
    this._source = structuredClone(expected);
    this._draft = expected;
    this._saving = false;
    this._beginPendingSync(expected);
    this._render();
  }

  _serviceSchedules(schedules) {
    return schedules.map((schedule) => {
      const result = {
        enabled: Boolean(schedule.enabled),
        days: schedule.days,
        start_time: schedule.start_time,
      };
      if (schedule.id !== undefined) result.schedule_id = schedule.id;
      if (schedule.end_time !== null) result.end_time = schedule.end_time;
      return result;
    });
  }

  _beginPendingSync(expected) {
    clearTimeout(this._syncTimeout);
    this._pendingSignature = this._scheduleSignature(expected);
    this._syncing = true;
    this._syncTimeout = setTimeout(() => this._finishSyncTimeout(), 30000);
    this._checkPendingSync();
  }

  _finishSyncTimeout() {
    this._syncing = false;
    this._pendingSignature = null;
    this._draft = null;
    this._collapsedSchedules = undefined;
    this._render();
  }

  _checkPendingSync() {
    if (!this._syncing || !this._pendingSignature) return;
    const state = this._hass?.states[this._config.entity];
    const reported = state?.attributes?.schedules;
    if (
      !reported ||
      this._scheduleSignature(reported) !== this._pendingSignature
    )
      return;
    clearTimeout(this._syncTimeout);
    this._syncing = false;
    this._pendingSignature = null;
    this._source = structuredClone(reported);
    this._draft = structuredClone(reported);
  }

  _scheduleSignature(schedules) {
    return JSON.stringify(
      schedules
        .map((schedule) => [
          Boolean(schedule.enabled),
          schedule.end_time || null,
          schedule.start_time,
          [...(schedule.days || [])].sort(),
        ])
        .sort((left, right) =>
          JSON.stringify(left).localeCompare(JSON.stringify(right)),
        ),
    );
  }

  _text(key) {
    return translationText(this, key);
  }

  async _loadTranslations() {
    if (!(await loadTranslations(this))) return;
    this._updateCardRegistration();
    this._render();
  }

  _updateCardRegistration() {
    const registration = window.customCards?.find(
      (card) => card.type === "toyota-charging-schedules-card",
    );
    if (!registration) return;
    registration.name = this._text("title");
    registration.description = this._text("description");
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
    const picker = document.createElement("ha-entity-picker");
    picker.label = this._text("select_sensor");
    picker.allowCustomEntity = true;
    picker.hass = this._hass;
    picker.includeDomains = ["sensor"];
    picker.value = this._config.entity;
    picker.addEventListener("value-changed", (event) => {
      this._config = { ...this._config, entity: event.detail.value };
      this.dispatchEvent(
        new CustomEvent("config-changed", {
          detail: { config: this._config },
          bubbles: true,
          composed: true,
        }),
      );
    });
    this.replaceChildren(picker);
  }

  _text(key) {
    return translationText(this, key);
  }

  async _loadTranslations() {
    if (await loadTranslations(this)) this._render();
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
  description: FALLBACK.get("description"),
});
