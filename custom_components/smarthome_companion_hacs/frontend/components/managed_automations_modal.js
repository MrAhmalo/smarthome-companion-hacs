// Managed Native HA Automations Editor & List (reusable in Modal & Settings Tab).
// Zero-blueprint switch/button editor strictly referencing Companion-configured entities.
import { h, icon, showToast, showConfirmDialog, navigate, domainOf } from '../lib/util.js';
import { EntityPicker } from './entity_picker.js';
import { CustomDropdown } from './custom_dropdown.js';

const MA_PRESS_OPTIONS = [
  { value: 'single_press', label: 'Einfachdruck' },
  { value: 'double_press', label: 'Doppeldruck' },
  { value: 'triple_press', label: 'Dreifachdruck' },
  { value: 'long_press', label: 'Langdruck' },
  { value: 'long_release', label: 'Langdruck Loslassen' },
];

const MA_ACTION_OPTIONS = [
  { value: 'toggle', label: 'Umschalten' },
  { value: 'turn_on', label: 'Einschalten' },
  { value: 'turn_off', label: 'Ausschalten (Watt-geschützt)' },
  { value: 'cover_open', label: 'Rollladen hoch' },
  { value: 'cover_close', label: 'Rollladen runter' },
  { value: 'cover_stop', label: 'Rollladen stopp' },
  { value: 'cover_toggle', label: 'Rollladen umschalten' },
  { value: 'scene', label: 'Szene aktivieren' },
  { value: 'script', label: 'Skript starten' },
];

const MA_MODE_OPTIONS = [
  { value: 'single', label: 'Einzeln' },
  { value: 'restart', label: 'Neu starten' },
  { value: 'queued', label: 'Warteschlange' },
  { value: 'parallel', label: 'Parallel' },
];

const MA_DRIFT_META = {
  clean: { label: 'Synchron', cls: 'clean' },
  modified: { label: 'In HA bearbeitet', cls: 'modified' },
  missing: { label: 'In HA gelöscht', cls: 'missing' },
};

const MA_TRIGGER_DOMAINS = ['event', 'binary_sensor', 'button', 'input_button'];

function _maLabelFrom(options, value, fallback = '') {
  const hit = options.find((o) => o.value === value);
  return hit ? hit.label : (fallback || value || '');
}

function _maDomainsForAction(action) {
  switch (action) {
    case 'cover_open':
    case 'cover_close':
    case 'cover_stop':
    case 'cover_toggle':
      return ['cover'];
    case 'scene':
      return ['scene'];
    case 'script':
      return ['script'];
    default:
      return ['light', 'switch', 'cover', 'fan', 'media_player'];
  }
}

function _maFriendlyName(hass, entityId) {
  if (!entityId) return '';
  return hass?.states?.[entityId]?.attributes?.friendly_name || entityId;
}

function _maNextFreePress(bindings) {
  const used = new Set((bindings || []).map((b) => b.press_type));
  for (const opt of MA_PRESS_OPTIONS) {
    if (!used.has(opt.value)) return opt.value;
  }
  return 'single_press';
}

function _maCloneBinding(b) {
  const targets = Array.isArray(b?.targets)
    ? b.targets.map((t) => String(t)).filter(Boolean)
    : [];
  const rawBright = b?.brightness_pct;
  const parsedBright = (rawBright !== null && rawBright !== undefined && Number.isFinite(Number(rawBright)))
    ? Math.max(5, Math.min(100, Math.round(Number(rawBright))))
    : null;
  return {
    press_type: String(b?.press_type || 'single_press'),
    action: String(b?.action || 'toggle'),
    targets,
    brightness_pct: parsedBright,
  };
}

export class ManagedAutomationsView {
  /**
   * @param {{
   *   hass: object,
   *   initialView?: 'list'|'create'|'edit',
   *   initialId?: string|null,
   *   embedded?: boolean,
   *   toastAnchor?: Element|ShadowRoot|null,
   *   onHeaderChange?: (info:{title:string, view:string}) => void,
   *   onRequestClose?: () => void,
   * }} opts
   */
  constructor({
    hass,
    initialView = 'list',
    initialId = null,
    embedded = false,
    toastAnchor = null,
    onHeaderChange = null,
    onRequestClose = null,
  }) {
    this.hass = hass;
    this.embedded = !!embedded;
    this.toastAnchor = toastAnchor;
    this.onHeaderChange = onHeaderChange;
    this.onRequestClose = onRequestClose;

    this._destroyed = false;
    this._controls = [];
    this.view = initialView === 'create' ? 'create' : 'list';
    this._initialId = initialId || null;
    this._searchQuery = '';
    this._loading = true;
    this._saving = false;
    this._error = null;

    this.items = [];
    this.configuredTriggerIds = new Set();
    this.configuredTargetIds = new Set();
    this.draft = null;
    this._editingItem = null;
    this._directCreate = initialView === 'create';

    this.el = h('div', { class: `ma-view${this.embedded ? ' ma-embedded' : ''}` });
    this._load();
  }

  _trackControl(ctrl) {
    if (ctrl) this._controls.push(ctrl);
    return ctrl;
  }

  _cleanupControls() {
    for (const c of this._controls) {
      try { c?.destroy?.(); } catch (_) { /* ignore */ }
    }
    this._controls = [];
  }

  destroy() {
    this._destroyed = true;
    this._cleanupControls();
    this.el?.remove();
  }

  _toast(msg, error = false) {
    showToast(this.toastAnchor || this.el, msg, { error });
  }

  _confirmRoot() {
    return this.toastAnchor || this.el || document.body;
  }

  async _load({ keepView = false } = {}) {
    if (this._destroyed) return;
    this._loading = true;
    this._error = null;
    if (!this.items.length && this.view === 'list') {
      this._render();
    }
    try {
      const res = await this.hass.callWS({ type: 'smarthome_companion/managed_automations/list' });
      if (this._destroyed) return;
      this.items = Array.isArray(res?.automations) ? res.automations : [];
      this.configuredTriggerIds = new Set(Array.isArray(res?.configured_trigger_ids) ? res.configured_trigger_ids : []);
      this.configuredTargetIds = new Set(Array.isArray(res?.configured_target_ids) ? res.configured_target_ids : []);

      if (!keepView && this._initialId) {
        const match = this.items.find((it) => it.id === this._initialId);
        this._initialId = null;
        if (match) {
          this._openEditor(match);
          this._loading = false;
          return;
        }
      }
      if (!keepView && this.view === 'create' && !this.draft) {
        this.draft = this._emptyDraft();
        this._editingItem = null;
      }
    } catch (err) {
      if (this._destroyed) return;
      this._error = err?.message || 'Laden fehlgeschlagen';
    } finally {
      this._loading = false;
      if (!this._destroyed) this._render();
    }
  }

  _emptyDraft() {
    return {
      id: null,
      name: '',
      trigger_entity: '',
      mode: 'single',
      bindings: [
        { press_type: 'single_press', action: 'toggle', targets: [], brightness_pct: null },
      ],
    };
  }

  _openEditor(item = null) {
    this._directCreate = false;
    this._editingItem = item || null;
    if (item) {
      this.view = 'edit';
      this.draft = {
        id: item.id,
        name: String(item.name || ''),
        trigger_entity: String(item.trigger_entity || ''),
        mode: String(item.mode || 'single'),
        bindings: (Array.isArray(item.bindings) && item.bindings.length)
          ? item.bindings.map(_maCloneBinding)
          : [{ press_type: 'single_press', action: 'toggle', targets: [], brightness_pct: null }],
      };
    } else {
      this.view = 'create';
      this.draft = this._emptyDraft();
    }
    this._render();
  }

  _backToList() {
    if (this._directCreate && this.onRequestClose) {
      this.onRequestClose();
      return;
    }
    this.view = 'list';
    this.draft = null;
    this._editingItem = null;
    this._render();
  }

  _summarizeBindings(item) {
    const bindings = Array.isArray(item?.bindings) ? item.bindings : [];
    const isEvent = String(item?.trigger_entity || '').startsWith('event.');
    const parts = [];
    for (const b of bindings) {
      const targets = Array.isArray(b?.targets) ? b.targets : [];
      const targetText = targets.length
        ? targets.map((eid) => _maFriendlyName(this.hass, eid)).join(', ')
        : _maLabelFrom(MA_ACTION_OPTIONS, b?.action, 'Aktion');
      if (isEvent) {
        parts.push(`${_maLabelFrom(MA_PRESS_OPTIONS, b?.press_type)}: ${targetText}`);
      } else {
        parts.push(`${_maLabelFrom(MA_ACTION_OPTIONS, b?.action)}: ${targetText}`);
      }
    }
    return parts.join(' · ');
  }

  async _handleReset(item) {
    if (!item?.id) return;
    let forceOverwrite = false;
    if (item.drift_status === 'modified') {
      const ok = await showConfirmDialog(this._confirmRoot(), {
        title: 'Änderungen überschreiben?',
        message: 'Manuelle HA-Anpassungen vorhanden.\nZurücksetzen stellt den Originalzustand wieder her.',
        confirmLabel: 'Überschreiben',
        cancelLabel: 'Abbrechen',
        danger: true,
      });
      if (!ok || this._destroyed) return;
      forceOverwrite = true;
    }
    try {
      const res = await this.hass.callWS({
        type: 'smarthome_companion/managed_automations/reset',
        id: item.id,
        force_overwrite: forceOverwrite,
      });
      if (res?.requires_confirmation && !forceOverwrite) {
        const ok = await showConfirmDialog(this._confirmRoot(), {
          title: 'Änderungen überschreiben?',
          message: 'Manuelle HA-Anpassungen erkannt.\nZurücksetzen überschreibt den HA-Zustand.',
          confirmLabel: 'Überschreiben',
          cancelLabel: 'Abbrechen',
          danger: true,
        });
        if (!ok || this._destroyed) return;
        await this.hass.callWS({
          type: 'smarthome_companion/managed_automations/reset',
          id: item.id,
          force_overwrite: true,
        });
      }
      if (this._destroyed) return;
      this._toast('Zurückgesetzt');
      await this._load({ keepView: true });
    } catch (err) {
      if (!this._destroyed) this._toast(`Fehler: ${err?.message || err}`, true);
    }
  }

  async _handleDelete(item) {
    if (!item?.id) return;
    const ok = await showConfirmDialog(this._confirmRoot(), {
      title: 'Automatisierung löschen?',
      message: `„${item.name || item.id}“ aus Home Assistant entfernen.`,
      confirmLabel: 'Löschen',
      cancelLabel: 'Abbrechen',
      danger: true,
    });
    if (!ok || this._destroyed) return;
    try {
      await this.hass.callWS({
        type: 'smarthome_companion/managed_automations/delete',
        id: item.id,
      });
      if (this._destroyed) return;
      this._toast('Gelöscht');
      await this._load({ keepView: true });
    } catch (err) {
      if (!this._destroyed) this._toast(`Fehler: ${err?.message || err}`, true);
    }
  }

  async _handleSave(forceOverwrite = false) {
    if (!this.draft || this._saving) return;
    const name = String(this.draft.name || '').trim();
    const trigger = String(this.draft.trigger_entity || '').trim();
    if (!name) {
      this._toast('Name eingeben', true);
      return;
    }
    if (!trigger) {
      this._toast('Auslöser wählen', true);
      return;
    }
    const validBindings = this.draft.bindings
      .filter((b) => Array.isArray(b.targets) && b.targets.length > 0)
      .map((b) => {
        const entry = {
          press_type: b.press_type || 'single_press',
          action: b.action || 'toggle',
          targets: [...b.targets],
        };
        if (entry.action === 'turn_on' && b.brightness_pct !== null && b.brightness_pct !== undefined) {
          entry.brightness_pct = Math.max(1, Math.min(100, Math.round(Number(b.brightness_pct))));
        }
        return entry;
      });
    if (!validBindings.length) {
      this._toast('Mindestens ein Zielgerät wählen', true);
      return;
    }

    const payload = {
      ...(this.draft.id ? { id: this.draft.id } : {}),
      name,
      trigger_entity: trigger,
      mode: this.draft.mode || 'single',
      bindings: validBindings,
    };

    this._saving = true;
    this._syncSaveButton();
    try {
      const res = await this.hass.callWS({
        type: 'smarthome_companion/managed_automations/save',
        automation: payload,
        force_overwrite: forceOverwrite,
      });
      if (this._destroyed) return;
      if (res?.requires_confirmation && !forceOverwrite) {
        this._saving = false;
        this._syncSaveButton();
        const ok = await showConfirmDialog(this._confirmRoot(), {
          title: 'Änderungen überschreiben?',
          message: 'Manuelle HA-Anpassungen erkannt.\nSpeichern überschreibt den HA-Zustand.',
          confirmLabel: 'Überschreiben',
          cancelLabel: 'Abbrechen',
          danger: true,
        });
        if (ok && !this._destroyed) {
          await this._handleSave(true);
        }
        return;
      }
      if (res?.saved) {
        this._toast('Gespeichert');
        this.view = 'list';
        this.draft = null;
        this._editingItem = null;
        this._directCreate = false;
        await this._load({ keepView: true });
      } else {
        this._toast('Speichern fehlgeschlagen', true);
      }
    } catch (err) {
      if (!this._destroyed) this._toast(`Fehler: ${err?.message || err}`, true);
    } finally {
      this._saving = false;
      this._syncSaveButton();
    }
  }

  _syncSaveButton() {
    if (this._saveBtn) {
      this._saveBtn.disabled = this._saving;
      this._saveBtn.replaceChildren(
        icon(this._saving ? 'mdi:loading' : 'mdi:content-save-outline'),
        this._saving ? 'Speichern…' : 'Speichern',
      );
    }
  }

  _render() {
    this._cleanupControls();
    this._saveBtn = null;

    if (this.view === 'list') {
      this.onHeaderChange?.({ title: 'Schalter & Taster', view: 'list' });
      this.el.replaceChildren(...this._renderList());
    } else {
      const title = this.view === 'edit' ? 'Automatisierung bearbeiten' : 'Neue Automatisierung';
      this.onHeaderChange?.({ title, view: this.view });
      this.el.replaceChildren(...this._renderEditor());
    }
  }

  _renderList() {
    const nodes = [];
    const toolbarChildren = [];

    if (this.items.length > 3) {
      const searchInput = h('input', {
        type: 'text',
        value: this._searchQuery,
        placeholder: 'Suchen (Name, Auslöser, Ziel)',
        onInput: (e) => {
          this._searchQuery = e.target.value.toLowerCase().trim();
          this._updateListRows();
        },
      });
      toolbarChildren.push(h('div', { class: 'search-bar ma-search' }, icon('mdi:magnify'), searchInput));
    } else {
      toolbarChildren.push(h('div', { class: 'ma-toolbar-caption' },
        this.items.length
          ? `${this.items.length} verwaltete ${this.items.length === 1 ? 'Automatisierung' : 'Automatisierungen'}`
          : 'Schalter & Taster ohne Blueprints'));
    }

    toolbarChildren.push(
      h('button', {
        type: 'button',
        class: 'btn primary ma-create-btn',
        onClick: () => this._openEditor(null),
      }, icon('mdi:plus'), 'Neue Automatisierung'),
    );
    nodes.push(h('div', { class: 'ma-toolbar' }, toolbarChildren));

    if (this._loading && !this.items.length) {
      nodes.push(h('div', { class: 'empty ma-empty' },
        icon('mdi:loading'),
        h('div', { class: 'ma-empty-title' }, 'Lade Automatisierungen')));
      return nodes;
    }

    if (this._error && !this.items.length) {
      nodes.push(h('div', { class: 'empty ma-empty' },
        icon('mdi:alert-circle-outline'),
        h('div', { class: 'ma-empty-title' }, 'Laden fehlgeschlagen'),
        h('div', { class: 'hint' }, this._error),
        h('button', {
          type: 'button',
          class: 'btn secondary',
          onClick: () => this._load(),
        }, icon('mdi:refresh'), 'Erneut versuchen')));
      return nodes;
    }

    if (!this.items.length) {
      nodes.push(h('div', { class: 'empty ma-empty' },
        icon('mdi:gesture-tap-button'),
        h('div', { class: 'ma-empty-title' }, 'Keine Schalter-Automatisierung'),
        h('div', { class: 'hint' }, '• Native HA-Automationen\n• Nur eingerichtete Geräte\n• Bearbeitbar direkt hier'),
        h('button', {
          type: 'button',
          class: 'btn primary',
          onClick: () => this._openEditor(null),
        }, icon('mdi:plus'), 'Neue Automatisierung')));
      return nodes;
    }

    this._listEl = h('div', { class: 'ma-list' });
    nodes.push(this._listEl);
    this._updateListRows();
    return nodes;
  }

  _updateListRows() {
    if (!this._listEl) return;
    const q = this._searchQuery;
    const filtered = !q ? this.items : this.items.filter((item) => {
      const hay = [
        item.name,
        item.trigger_entity,
        _maFriendlyName(this.hass, item.trigger_entity),
        this._summarizeBindings(item),
      ].join(' ').toLowerCase();
      return hay.includes(q);
    });

    if (!filtered.length) {
      this._listEl.replaceChildren(
        h('div', { class: 'empty ma-empty-inline' }, 'Keine Treffer'),
      );
      return;
    }

    this._listEl.replaceChildren(...filtered.map((item) => {
      const drift = MA_DRIFT_META[item.drift_status] || MA_DRIFT_META.clean;
      const triggerName = _maFriendlyName(this.hass, item.trigger_entity);
      const summary = this._summarizeBindings(item);
      const subParts = [triggerName, summary].filter(Boolean).join(' · ');

      return h('div', {
        class: 'ma-row',
        role: 'button',
        tabindex: '0',
        onClick: () => this._openEditor(item),
        onKeydown: (e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            this._openEditor(item);
          }
        },
      },
      h('div', { class: 'ma-row-main' },
        h('div', { class: 'ma-row-title-line' },
          h('span', { class: 'ma-row-title' }, item.name || item.id),
          h('span', { class: `ma-status ${drift.cls}` },
            h('span', { class: `ma-status-dot ${drift.cls}`, 'aria-hidden': 'true' }),
            drift.label)),
        subParts ? h('div', { class: 'ma-row-sub' }, subParts) : null),
      h('div', {
        class: 'ma-row-actions',
        onClick: (e) => e.stopPropagation(),
      },
      h('button', {
        type: 'button',
        class: 'icon-btn ma-action-btn',
        title: 'Bearbeiten',
        'aria-label': 'Bearbeiten',
        onClick: () => this._openEditor(item),
      }, icon('mdi:pencil-outline')),
      h('button', {
        type: 'button',
        class: `icon-btn ma-action-btn${item.drift_status === 'modified' ? ' ma-warn' : ''}`,
        title: 'Zurücksetzen',
        'aria-label': 'Zurücksetzen',
        onClick: () => this._handleReset(item),
      }, icon('mdi:restore')),
      item.ha_id ? h('button', {
        type: 'button',
        class: 'icon-btn ma-action-btn ma-subtle',
        title: 'In Home Assistant öffnen',
        'aria-label': 'In Home Assistant öffnen',
        onClick: () => {
          navigate(`/config/automation/edit/${encodeURIComponent(item.ha_id)}`);
          this.onRequestClose?.();
        },
      }, icon('mdi:open-in-new')) : null,
      h('button', {
        type: 'button',
        class: 'icon-btn ma-action-btn ma-danger',
        title: 'Löschen',
        'aria-label': 'Löschen',
        onClick: () => this._handleDelete(item),
      }, icon('mdi:delete-outline'))));
    }));
  }

  _renderEditor() {
    if (!this.draft) this.draft = this._emptyDraft();
    const isEvent = String(this.draft.trigger_entity || '').startsWith('event.');
    const nodes = [];

    nodes.push(h('div', { class: 'ma-editor-head' },
      h('button', {
        type: 'button',
        class: 'btn secondary small',
        onClick: () => this._backToList(),
      }, icon('mdi:arrow-left'), this._directCreate ? 'Abbrechen' : 'Übersicht'),
      this._editingItem?.ha_id ? h('button', {
        type: 'button',
        class: 'btn secondary small ma-ha-link',
        onClick: () => {
          navigate(`/config/automation/edit/${encodeURIComponent(this._editingItem.ha_id)}`);
          this.onRequestClose?.();
        },
      }, icon('mdi:open-in-new'), 'In HA öffnen') : null));

    if (this._editingItem?.drift_status === 'modified') {
      nodes.push(h('div', { class: 'ma-inline-notice modified' },
        h('span', { class: 'ma-status-dot modified', 'aria-hidden': 'true' }),
        'Manuell in HA angepasst · Speichern fragt vor Überschreiben nach'));
    } else if (this._editingItem?.drift_status === 'missing') {
      nodes.push(h('div', { class: 'ma-inline-notice missing' },
        h('span', { class: 'ma-status-dot missing', 'aria-hidden': 'true' }),
        'In HA gelöscht · Speichern legt die Automatisierung neu an'));
    }

    // Basis section
    const nameInput = h('input', {
      type: 'text',
      value: this.draft.name,
      placeholder: 'z. B. Flur Taster',
      onInput: (e) => { this.draft.name = e.target.value; },
    });

    const triggerPicker = this._trackControl(new EntityPicker({
      hass: this.hass,
      value: this.draft.trigger_entity,
      domain: MA_TRIGGER_DOMAINS,
      placeholder: this.configuredTriggerIds.size
        ? 'Eingerichteten Taster wählen'
        : 'Kein Taster eingerichtet',
      filter: (eid) => this.configuredTriggerIds.has(eid),
      onChange: (val) => {
        const prevIsEvent = String(this.draft.trigger_entity || '').startsWith('event.');
        const nextIsEvent = String(val || '').startsWith('event.');
        this.draft.trigger_entity = val || '';
        if (prevIsEvent !== nextIsEvent) {
          if (!nextIsEvent && this.draft.bindings.length > 1) {
            this.draft.bindings = [this.draft.bindings[0]];
          }
          this._render();
        }
      },
    }));

    const modeDropdown = this._trackControl(new CustomDropdown({
      options: MA_MODE_OPTIONS,
      value: this.draft.mode,
      searchable: false,
      onChange: (val) => { this.draft.mode = val || 'single'; },
    }));

    nodes.push(h('section', { class: 'ma-section' },
      h('div', { class: 'section-title' }, 'Grundlagen'),
      h('div', { class: 'fields' },
        h('div', { class: 'field' }, h('span', { class: 'field-label' }, 'Name'), nameInput),
        h('div', { class: 'field' },
          h('span', { class: 'field-label' }, 'Auslöser'),
          triggerPicker.el,
          !this.configuredTriggerIds.size
            ? h('span', { class: 'hint' }, 'Kein Taster eingerichtet · zuerst Gerät anlegen')
            : null),
        h('div', { class: 'field' }, h('span', { class: 'field-label' }, 'Ausführung'), modeDropdown.el))));

    // Bindings section
    const bindingNodes = this.draft.bindings.map((binding, idx) =>
      this._renderBinding(binding, idx, isEvent),
    );

    const addBindingBtn = isEvent ? h('button', {
      type: 'button',
      class: 'btn secondary',
      onClick: () => {
        this.draft.bindings.push({
          press_type: _maNextFreePress(this.draft.bindings),
          action: 'toggle',
          targets: [],
          brightness_pct: null,
        });
        this._render();
      },
    }, icon('mdi:plus'), 'Belegung hinzufügen') : null;

    nodes.push(h('section', { class: 'ma-section' },
      h('div', { class: 'ma-section-head' },
        h('div', { class: 'section-title' }, isEvent ? 'Belegungen' : 'Aktion'),
        addBindingBtn),
      h('div', { class: 'ma-bindings' }, bindingNodes)));

    // Editor actions
    this._saveBtn = h('button', {
      type: 'button',
      class: 'btn primary',
      disabled: this._saving,
      onClick: () => this._handleSave(false),
    }, icon('mdi:content-save-outline'), 'Speichern');

    nodes.push(h('div', { class: 'ma-editor-foot' },
      h('button', {
        type: 'button',
        class: 'btn secondary',
        onClick: () => this._backToList(),
      }, 'Abbrechen'),
      this._saveBtn));

    return nodes;
  }

  _renderBinding(binding, idx, isEvent) {
    const controls = [];

    if (isEvent) {
      const pressDrop = this._trackControl(new CustomDropdown({
        options: MA_PRESS_OPTIONS,
        value: binding.press_type,
        searchable: false,
        onChange: (val) => { binding.press_type = val || 'single_press'; },
      }));
      controls.push(h('div', { class: 'field' },
        h('span', { class: 'field-label' }, 'Druckart'),
        pressDrop.el));
    }

    const actionDrop = this._trackControl(new CustomDropdown({
      options: MA_ACTION_OPTIONS,
      value: binding.action,
      searchable: false,
      onChange: (val) => {
        binding.action = val || 'toggle';
        const allowedDomains = new Set(_maDomainsForAction(binding.action));
        binding.targets = binding.targets.filter((eid) => allowedDomains.has(domainOf(eid)));
        if (binding.action !== 'turn_on') binding.brightness_pct = null;
        this._render();
      },
    }));
    controls.push(h('div', { class: 'field' },
      h('span', { class: 'field-label' }, 'Aktion'),
      actionDrop.el));

    // Optional brightness toggle for turn_on
    let brightnessRow = null;
    if (binding.action === 'turn_on') {
      const hasBrightness = binding.brightness_pct !== null && binding.brightness_pct !== undefined;
      const toggleInput = h('input', {
        type: 'checkbox',
        class: 'cd-sr-checkbox',
        checked: hasBrightness,
        onChange: (e) => {
          binding.brightness_pct = e.target.checked ? 100 : null;
          this._render();
        },
      });
      const pctInput = hasBrightness ? h('input', {
        type: 'number',
        class: 'ma-pct-input',
        min: '5',
        max: '100',
        step: '5',
        value: String(binding.brightness_pct),
        onInput: (e) => {
          const n = Number(e.target.value);
          if (Number.isFinite(n)) binding.brightness_pct = Math.max(1, Math.min(100, Math.round(n)));
        },
      }) : null;
      brightnessRow = h('div', { class: 'ma-brightness-row' },
        h('label', { class: 'ma-toggle-label' },
          toggleInput,
          h('span', { class: `ma-switch-track${hasBrightness ? ' on' : ''}`, 'aria-hidden': 'true' }),
          h('span', {}, 'Helligkeit vorgeben')),
        hasBrightness ? h('div', { class: 'ma-pct-wrap' }, pctInput, h('span', { class: 'ma-pct-unit' }, '%')) : null);
    }

    const allowedDomains = _maDomainsForAction(binding.action);
    const allowedDomainSet = new Set(allowedDomains);
    const targetChips = binding.targets.length
      ? h('div', { class: 'ma-target-chips' }, binding.targets.map((eid) => h('span', { class: 'ma-target-chip' },
          h('span', { class: 'ma-target-chip-name' }, _maFriendlyName(this.hass, eid)),
          h('button', {
            type: 'button',
            class: 'ma-chip-remove',
            'aria-label': `${_maFriendlyName(this.hass, eid)} entfernen`,
            onClick: () => {
              binding.targets = binding.targets.filter((t) => t !== eid);
              this._render();
            },
          }, icon('mdi:close')))))
      : h('div', { class: 'ma-no-targets' }, 'Noch kein Zielgerät gewählt');

    const hasAvailableTarget = Array.from(this.configuredTargetIds).some(
      (eid) => allowedDomainSet.has(domainOf(eid)) && !binding.targets.includes(eid),
    );
    const targetPicker = this._trackControl(new EntityPicker({
      hass: this.hass,
      value: '',
      domain: allowedDomains,
      allowClear: false,
      placeholder: hasAvailableTarget ? 'Zielgerät hinzufügen' : 'Kein passendes Gerät eingerichtet',
      filter: (eid) => this.configuredTargetIds.has(eid) && !binding.targets.includes(eid),
      onChange: (val) => {
        if (val && !binding.targets.includes(val)) {
          binding.targets.push(val);
          this._render();
        }
      },
    }));

    return h('div', { class: 'ma-binding' },
      h('div', { class: 'ma-binding-head' },
        h('span', { class: 'ma-binding-title' },
          isEvent ? _maLabelFrom(MA_PRESS_OPTIONS, binding.press_type) : `Aktion ${idx + 1}`),
        this.draft.bindings.length > 1 ? h('button', {
          type: 'button',
          class: 'icon-btn ma-action-btn ma-danger',
          title: 'Belegung entfernen',
          'aria-label': 'Belegung entfernen',
          onClick: () => {
            this.draft.bindings.splice(idx, 1);
            this._render();
          },
        }, icon('mdi:close')) : null),
      h('div', { class: 'fields' }, controls),
      brightnessRow,
      h('div', { class: 'field ma-targets-field' },
        h('span', { class: 'field-label' }, 'Zielgeräte'),
        targetChips,
        targetPicker.el));
  }
}

export class ManagedAutomationsModal {
  /**
   * @param {{hass:object, initialView?:'list'|'create'|'edit', initialId?:string|null, onClose?:Function}} opts
   */
  constructor({ hass, initialView = 'list', initialId = null, onClose = null }) {
    this.hass = hass;
    this.onClose = onClose;

    this._titleEl = h('h2', {}, initialView === 'create' ? 'Neue Automatisierung' : 'Schalter & Taster');
    this.el = h('div', {
      class: 'overlay',
      onClick: (e) => { if (e.target === this.el) this._close(); },
    });

    this.view = new ManagedAutomationsView({
      hass,
      initialView,
      initialId,
      embedded: false,
      toastAnchor: this.el,
      onHeaderChange: ({ title }) => { this._titleEl.textContent = title; },
      onRequestClose: () => this._close(),
    });

    const dialog = h('div', {
      class: 'dialog ma-dialog',
      role: 'dialog',
      'aria-modal': 'true',
      'aria-label': 'Automatisierungen',
    },
    h('div', { class: 'dialog-head' },
      h('div', { class: 'dialog-head-icon' }, icon('mdi:gesture-tap-button')),
      this._titleEl,
      h('button', {
        type: 'button',
        class: 'icon-btn',
        'aria-label': 'Schließen',
        title: 'Schließen',
        onClick: () => this._close(),
      }, icon('mdi:close'))),
    h('div', { class: 'dialog-body ma-dialog-body' }, this.view.el));

    this.el.append(dialog);

    this._onKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        this._close();
      }
    };
    document.addEventListener('keydown', this._onKeyDown);
  }

  _close() {
    this.destroy();
    this.onClose?.();
  }

  destroy() {
    if (this._onKeyDown) {
      document.removeEventListener('keydown', this._onKeyDown);
      this._onKeyDown = null;
    }
    this.view?.destroy?.();
    this.view = null;
    this.el?.remove();
    this.el = null;
  }
}
