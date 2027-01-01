import {
  h, icon, resolveColor, renderTrashBin, showToast, showConfirmDialog, preserveScroll,
  enablePointerReorder, BUILTIN_VIEWS,
} from '../lib/util.js';
import { EntityPicker } from './entity_picker.js';
import { IconPicker } from './icon_picker.js';
import { ColorPicker } from './color_picker.js';
import { CustomDropdown } from './custom_dropdown.js';
import { DEVICE_CATEGORIES, createGroupCard, createDeviceRoomSection } from './device_list.js';
import { RoomSettingsForm, EXPAND_OPTIONS } from './room_settings_form.js';
import { ManagedAutomationsView } from './managed_automations_modal.js';

const clone = (v) => JSON.parse(JSON.stringify(v ?? null));

const TAP_OPTIONS = [
  ['more-info', 'Details öffnen'], ['navigate', 'Seite öffnen'], ['service', 'Dienst ausführen'], ['none', 'Keine Aktion'],
];
const VISIBLE_OPTIONS = [
  ['always', 'Immer'], ['above', 'Wert größer als'], ['below', 'Wert kleiner als'],
  ['state_in', 'Status ist (Liste)'], ['state_not_in', 'Status ist nicht (Liste)'],
];
const VIEW_NAV_CHOICES = [
  ...BUILTIN_VIEWS.map((v) => [`companion:${v.id}`, `Ansicht: ${v.label}`]),
];

export class Settings {
  /**
   * @param {{hass:object, config:object, layout:object, users:Array, onClose:Function, onSaved:Function, onOpenDevice?:Function, onOpenGroup?:Function}} opts
   */
  constructor({ hass, config, layout, users, onClose, onSaved, onOpenDevice, onOpenGroup }) {
    this.hass = hass;
    this.users = users || [];
    this.areas = layout.areas || [];
    this.onClose = onClose;
    this.onSaved = onSaved;
    this.onOpenDevice = onOpenDevice;
    this.onOpenGroup = onOpenGroup;
    this.draft = clone(config) || {};
    this.draft.rooms ||= {};
    this.draft.views ||= {};

    // Keep complete editable room metadata (icon, sensor specs, user_expanded, visible_users, tiles)
    this.rooms = (layout.rooms || []).map((r) => ({
      area_id: r.area_id,
      name: r.name,
      origName: r.name,
      icon: r.icon || 'mdi:home-outline',
      all_sensors: r.all_sensors || {},
      sensor_prefs: clone(r.sensor_prefs || {}),
      mode: r.mode || 'collapsed',
      expanded_users: [...(r.expanded_users || [])],
      user_expanded: clone(r.user_expanded || {}),
      visible_users: [...(r.visible_users || [])],
      tiles: (r.tiles || []).map((t) => ({
        key: t.key, name: t.name, entity_id: t.entity_id,
        hidden: !!t.hidden, users: [...(t.users || [])],
      })),
    }));

    this._openRoomIds = new Set();
    this._openRowKeys = new Set();
    this._dndCleanups = [];
    this.hybridPreferredProtocol = 'zigbee';
    this._hybridSettingsLoaded = false;
    this._confirmingClose = false;
    this._dirty = false;

    this.tab = 'rooms';
    this.tabs = [
      ['rooms', 'Räume & Kacheln', () => this._tabRooms(), 'mdi:floor-plan', 'Räume'],
      ['home', 'Startseite', () => this._tabHome(), 'mdi:home-outline', 'Start'],
      ['infos', 'Infos & Dienste', () => this._tabInfos(), 'mdi:weather-partly-cloudy', 'Infos'],
      ['nav', 'Navigation & Design', () => this._tabNavAndDesign(), 'mdi:palette-outline', 'Design'],
      ['devices', 'Geräte', () => this._tabDevices(), 'mdi:devices', 'Geräte'],
      ['automations', 'Automationen', () => this._tabAutomations(), 'mdi:gesture-tap-button', 'Auto'],
    ];
    this._build();
    this.hass?.callWS?.({ type: 'smarthome_companion/hybrids/get' })
      ?.then((res) => {
        const pref = res?.hybrid_settings?.preferred_protocol;
        if (pref) this.hybridPreferredProtocol = pref;
        this._hybridSettingsLoaded = true;
        if (this.tab === 'nav' && this.el) this._renderBody(true);
      })
      ?.catch(() => {});
  }

  _markDirty() {
    if (!this._dirty) {
      this._dirty = true;
      this._syncFooter();
    }
  }

  _isDirty() {
    return !!this._dirty;
  }

  // ═══════════ Shell ═══════════
  _track(picker) {
    (this._pickers ||= []).push(picker);
    return picker;
  }

  _trackDnd(cleanupFn) {
    if (typeof cleanupFn === 'function') this._dndCleanups.push(cleanupFn);
  }

  _destroyPickers() {
    for (const p of (this._pickers || [])) {
      try { p?.destroy?.(); } catch {}
    }
    this._pickers = [];
    for (const fn of (this._dndCleanups || [])) {
      try { fn(); } catch {}
    }
    this._dndCleanups = [];
  }

  destroy() {
    this._destroyPickers();
    if (this._onKeyDown) {
      document.removeEventListener('keydown', this._onKeyDown);
      this._onKeyDown = null;
    }
    this.el?.remove();
    this.el = null;
  }

  async _close(next = this.onClose) {
    if (this._confirmingClose) return;
    if (this._isDirty()) {
      this._confirmingClose = true;
      const discard = await showConfirmDialog(this.el || document.body, {
        title: 'Änderungen verwerfen?',
        message: 'Beim Verlassen gehen deine ungespeicherten Änderungen verloren.',
        confirmLabel: 'Verwerfen',
        cancelLabel: 'Weiter bearbeiten',
        danger: true,
      });
      this._confirmingClose = false;
      if (!discard || !this.el) return;
    }
    this.destroy();
    next?.();
  }

  _syncFooter() {
    if (!this.saveBtn || !this.cancelBtn) return;
    const isStandalone = (this.tab === 'devices' || this.tab === 'automations') && !this._isDirty();
    this.cancelBtn.hidden = isStandalone;
    this.status.textContent = this._dirty ? 'Ungespeicherte Änderungen' : '';
    this.saveBtn.replaceChildren(
      icon(isStandalone ? 'mdi:check' : 'mdi:content-save'),
      isStandalone ? 'Schließen' : 'Speichern',
    );
  }

  _build() {
    this.body = h('div', {
      class: 'dialog-body',
      onInput: () => { if (this.tab !== 'devices' && this.tab !== 'automations') this._markDirty(); },
      onChange: () => { if (this.tab !== 'devices' && this.tab !== 'automations') this._markDirty(); },
    });
    this.tabBar = h('nav', { class: 'settings-nav', 'aria-label': 'Einstellungsbereiche' });
    this.status = h('span', { class: 'settings-status', role: 'status' });
    this.cancelBtn = h('button', { class: 'btn secondary', type: 'button', onClick: () => this._close() }, 'Abbrechen');
    this.saveBtn = h('button', {
      class: 'btn primary',
      type: 'button',
      onClick: () => {
        if ((this.tab === 'devices' || this.tab === 'automations') && !this._isDirty()) { this._close(); return; }
        this._save();
      },
    }, icon('mdi:content-save'), 'Speichern');
    this.el = h('div', { class: 'overlay', onClick: (e) => { if (e.target === this.el) this._close(); } },
      h('div', { class: 'dialog settings-dialog', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Einstellungen' },
        h('div', { class: 'dialog-head' },
          h('div', { class: 'dialog-head-icon' }, icon('mdi:cog-outline')),
          h('h2', {}, 'Einstellungen'),
          h('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Schließen', title: 'Schließen', onClick: () => this._close() }, icon('mdi:close'))),
        h('div', { class: 'settings-main' }, this.tabBar, this.body),
        h('div', { class: 'dialog-foot' }, this.status,
          h('div', { class: 'dialog-foot-actions' }, this.cancelBtn, this.saveBtn))));
    this._onKeyDown = (e) => {
      if (e.key === 'Escape') this._close();
    };
    document.addEventListener('keydown', this._onKeyDown);
    this._renderTabs();
    this._renderBody();
    this._syncFooter();
  }

  _renderTabs() {
    this.tabBar.replaceChildren(...this.tabs.map(([id, label, , glyph, short]) => h('button', {
      type: 'button', 'aria-label': label, 'aria-current': String(id === this.tab),
      onClick: (event) => {
        if (this.tab === id) return;
        this.tab = id;
        this.tabBar.querySelector('[aria-current="true"]').setAttribute('aria-current', 'false');
        event.currentTarget.setAttribute('aria-current', 'true');
        this._renderBody();
      },
    }, icon(glyph), h('span', { class: 'full-label' }, label), h('span', { class: 'short-label' }, short))));
  }

  _renderBody(keepScroll = false) {
    const top = this.body.scrollTop;
    this._destroyPickers();
    const render = this.tabs.find(([id]) => id === this.tab)[2];
    this.body.replaceChildren(...render());
    this.body.scrollTop = keepScroll ? top : 0;
    this._syncFooter();
  }

  async _save() {
    const config = clone(this.draft);
    config.room_order = this.rooms.map((r) => r.area_id);
    config.tile_order = {};
    config.tile_users = {};
    config.hidden_tiles = [];

    const renamedRooms = [];
    for (const room of this.rooms) {
      const rc = config.rooms[room.area_id];
      if (rc) {
        const nextName = (rc.name || room.name || '').trim();
        if (room.area_id !== '__none__' && nextName && nextName !== room.origName) {
          renamedRooms.push({ area_id: room.area_id, name: nextName });
        }
        // Keep area name out of saved dashboard config (stored in HA Area Registry)
        delete rc.name;
      }
      config.tile_order[room.area_id] = room.tiles.map((t) => t.key);
      for (const t of room.tiles) {
        if (t.hidden) config.hidden_tiles.push(t.key);
        if (t.users.length) config.tile_users[t.key] = t.users;
      }
    }

    this.saveBtn.disabled = true;
    try {
      for (const rr of renamedRooms) {
        try {
          await this.hass.callWS({
            type: 'smarthome_companion/dashboard/room_update',
            area_id: rr.area_id,
            name: rr.name,
          });
        } catch (renameErr) {
          if (/unknown_command|not found|unknown command/i.test(String(renameErr?.code || renameErr?.message || renameErr))) {
            try {
              await this.hass.callWS({ type: 'config/area_registry/update', area_id: rr.area_id, name: rr.name });
            } catch (_) { /* ignore in dev mock */ }
          } else {
            throw renameErr;
          }
        }
      }
      const res = await this.hass.callWS({ type: 'smarthome_companion/dashboard/save', config });
      if (res?.save_failed) throw new Error('Speichern fehlgeschlagen');
      if (this.hybridPreferredProtocol) {
        await this.hass.callWS({
          type: 'smarthome_companion/hybrids/settings',
          preferred_protocol: this.hybridPreferredProtocol,
        }).catch(() => {});
      }
      this.destroy();
      this.onSaved();
    } catch (err) {
      this.saveBtn.disabled = false;
      this.onSaved(err);
    }
  }

  // ═══════════ Field builders ═══════════
  _field(label, input, cls = '') {
    return h('div', { class: `field ${cls}`.trim() }, h('span', { class: 'field-label' }, label), input);
  }

  _text(obj, key, label, { placeholder = '', list = '', type = 'text', onChange } = {}) {
    const input = h('input', {
      type, value: obj[key] ?? '', placeholder, ...(list ? { list } : {}),
      onInput: (e) => {
        const v = e.target.value;
        if (type === 'number') obj[key] = v === '' ? undefined : Number(v);
        else if (v === '') delete obj[key]; else obj[key] = v;
        onChange?.(obj[key]);
      },
    });
    return this._field(label, input);
  }

  _entity(obj, key, label, opts = {}) {
    const picker = this._track(new EntityPicker({
      hass: this.hass,
      value: obj[key] || '',
      placeholder: opts.placeholder || 'Entität suchen',
      domain: opts.domain,
      filter: opts.filter,
      onChange: (val) => {
        if (val) obj[key] = val;
        else delete obj[key];
        this._markDirty();
        opts.onChange?.(val);
      },
    }));
    return this._field(label, picker.el);
  }

  _select(obj, key, label, options, fallback = options[0][0], onChange) {
    const val = obj[key] ?? fallback;
    const cdd = this._track(new CustomDropdown({
      options: options.map(([v, l, ic]) => ({ value: v, label: l, ...(ic ? { icon: ic } : {}) })),
      value: val,
      onChange: (v) => {
        obj[key] = v;
        this._markDirty();
        onChange?.(v);
      },
    }));
    return this._field(label, cdd.el);
  }

  _check(obj, key, label, onChange) {
    const switchUi = h('span', { class: 'switch-ui', ...(obj[key] ? { 'data-active': '' } : {}), 'aria-hidden': 'true' });
    const input = h('input', {
      type: 'checkbox',
      class: 'cd-sr-checkbox',
      checked: !!obj[key],
      onChange: (e) => {
        obj[key] = e.target.checked;
        switchUi.toggleAttribute('data-active', !!obj[key]);
        onChange?.(e.target.checked);
        this._syncFooter();
      },
    });
    return h('label', { class: 'field check cd-switch-row' },
      input,
      h('span', { class: 'cd-switch-label' }, label),
      switchUi);
  }

  _multiEntity(obj, key, label, opts = {}) {
    obj[key] ||= [];
    const chipsWrap = h('div', { class: 'user-chips' });
    const renderChips = () => {
      const list = Array.isArray(obj[key]) ? obj[key] : [];
      if (!list.length) {
        chipsWrap.replaceChildren(h('span', { class: 'hint' }, opts.emptyText || 'Keine Entität ausgewählt'));
        return;
      }
      chipsWrap.replaceChildren(...list.map((eid, idx) => {
        const fname = this.hass?.states?.[eid]?.attributes?.friendly_name || eid;
        return h('span', { class: 'badge-chip', style: { gap: '6px' } },
          h('span', { title: eid }, fname),
          h('button', {
            type: 'button',
            class: 'mini-btn',
            style: { width: '20px', height: '20px', minWidth: '20px', minHeight: '20px' },
            'aria-label': `${fname} entfernen`,
            onClick: () => {
              this._markDirty();
              obj[key].splice(idx, 1);
              renderChips();
              opts.onChange?.(obj[key]);
            },
          }, icon('mdi:close')));
      }));
    };

    const picker = this._track(new EntityPicker({
      hass: this.hass,
      value: '',
      placeholder: opts.placeholder || 'Entität hinzufügen...',
      domain: opts.domain,
      filter: opts.filter,
      allowClear: false,
      onChange: (val) => {
        if (!val) return;
        obj[key] ||= [];
        if (!obj[key].includes(val)) {
          this._markDirty();
          obj[key].push(val);
          renderChips();
          opts.onChange?.(obj[key]);
        }
        picker.setValue?.('');
      },
    }));
    renderChips();
    return this._field(label, h('div', { style: { display: 'grid', gap: '8px', minWidth: '0' } }, chipsWrap, picker.el));
  }

  _navPathField(obj, key, label) {
    const cur = obj[key] || '';
    const known = VIEW_NAV_CHOICES.filter(([v]) => v).map(([v, l]) => [
      v.startsWith('companion:') ? `/lovelace/${v.slice('companion:'.length)}` : v,
      l,
    ]);
    const normalized = cur.startsWith('companion:') ? `/lovelace/${cur.slice('companion:'.length)}` : cur;
    const isKnown = known.some(([p]) => p === normalized);
    const cdd = this._track(new CustomDropdown({
      options: [
        { value: '', label: 'Kein Ziel' },
        ...known.map(([v, l]) => ({ value: v, label: l })),
      ],
      value: isKnown ? normalized : '',
      onChange: (v) => {
        if (v) obj[key] = v;
        else delete obj[key];
        this._markDirty();
      },
    }));
    return this._field(label, cdd.el);
  }

  _serviceField(obj, key, label) {
    const cur = obj[key] || '';
    const svcs = [];
    const reg = this.hass?.services || {};
    for (const [dom, actions] of Object.entries(reg)) {
      if (!actions || typeof actions !== 'object') continue;
      for (const act of Object.keys(actions)) {
        svcs.push(`${dom}.${act}`);
      }
    }
    svcs.sort();
    const common = ['input_boolean.turn_on', 'input_boolean.toggle', 'script.turn_on', 'light.toggle', 'switch.toggle', 'homeassistant.toggle'];
    const allOpts = [...new Set([...(cur ? [cur] : []), ...common, ...svcs.slice(0, 60)])];
    const cdd = this._track(new CustomDropdown({
      options: [{ value: '', label: 'Dienst wählen...' }, ...allOpts.map((s) => ({ value: s, label: s }))],
      value: cur,
      onChange: (v) => {
        if (v) obj[key] = v; else delete obj[key];
        this._markDirty();
      },
    }));
    const note = svcs.length > 60
      ? h('span', { class: 'hint', style: { fontSize: '11px' } }, `Auswahl zeigt Top 60 von ${svcs.length} Diensten (Suchfeld nutzen)`)
      : null;
    return this._field(label, note ? h('div', { style: { display: 'grid', gap: '4px' } }, cdd.el, note) : cdd.el);
  }

  _csv(obj, key, label, placeholder = '') {
    const input = h('input', {
      type: 'text', value: (obj[key] || []).join(', '), placeholder, list: 'cd-entities',
      onInput: (e) => { obj[key] = e.target.value.split(',').map((s) => s.trim()).filter(Boolean); },
    });
    return this._field(label, input);
  }

  _usersField(arr, label, onChange) {
    const wrap = h('div', { class: 'user-chips' });
    const render = () => wrap.replaceChildren(...this.users.map((u) => h('button', {
      class: 'user-chip', type: 'button', ...(arr.includes(u.id) ? { 'data-on': '' } : {}),
      onClick: () => {
        const i = arr.indexOf(u.id);
        if (i >= 0) arr.splice(i, 1); else arr.push(u.id);
        this._markDirty();
        onChange?.(arr);
        render();
      },
    }, u.name || u.id)));
    render();
    return this._field(`${label} (leer = alle)`, wrap);
  }

  _color(obj, key, label) {
    const picker = this._track(new ColorPicker({
      value: obj[key] || '',
      label,
      onChange: (val) => {
        if (val) obj[key] = val;
        else delete obj[key];
        this._markDirty();
      },
    }));
    return this._field(label, picker.el);
  }

  _icon(obj, key, label, placeholder = 'mdi:...') {
    const picker = this._track(new IconPicker({
      hass: this.hass,
      value: obj[key] || '',
      placeholder,
      onChange: (val) => {
        if (val) obj[key] = val;
        else delete obj[key];
        this._markDirty();
      },
    }));
    return this._field(label, picker.el);
  }

  /** Reorderable collapsible list of object rows with Drag Handle + Arrows. */
  _list(arr, { rowTitle, rowSub, fields, make, addLabel = 'Hinzufügen', groupKey = 'list', startOpen = false }) {
    const wrap = h('div', { class: 'reorder-list' });
    const listWrap = h('div', { class: 'reorder-items' });
    let dndStop = null;

    const move = (from, to) => {
      if (from < 0 || to < 0 || from >= arr.length || to >= arr.length || from === to) return;
      const [item] = arr.splice(from, 1);
      this._markDirty();
      arr.splice(to, 0, item);
      render();
    };

    const render = () => {
      dndStop?.();
      listWrap.replaceChildren(...arr.map((item, i) => {
        const itemKey = `${groupKey}:${i}:${item.entity_id || item.path || item.pattern || item.name || ''}`;
        const isOpen = startOpen || this._openRowKeys.has(itemKey);
        const bodyEl = h('div', { class: 'fields', hidden: !isOpen }, ...(isOpen ? fields(item, render) : []));
        const chevEl = icon('mdi:chevron-down');
        return h('div', { class: `row-card accordion-row${isOpen ? ' open' : ''}`, 'data-reorder-item': '' },
          h('div', {
            class: 'row-head acc-toggle-head',
            onClick: () => {
              if (this._openRowKeys.has(itemKey)) this._openRowKeys.delete(itemKey);
              else this._openRowKeys.add(itemKey);
              render();
            },
          },
            h('span', { class: 'drag-handle', title: 'Ziehen zum Sortieren', onClick: (e) => e.stopPropagation() }, icon('mdi:drag')),
            h('div', { class: 'acc-title-wrap' },
              h('div', { class: 'row-title' }, rowTitle(item, i)),
              rowSub ? h('div', { class: 'acc-sub' }, rowSub(item, i)) : null),
            this._miniBtn('mdi:arrow-up', 'Nach oben', i === 0, (e) => { e.stopPropagation(); move(i, i - 1); }),
            this._miniBtn('mdi:arrow-down', 'Nach unten', i === arr.length - 1, (e) => { e.stopPropagation(); move(i, i + 1); }),
            this._miniBtn('mdi:delete-outline', 'Entfernen', false, (e) => { e.stopPropagation(); arr.splice(i, 1); this._markDirty(); render(); }),
            h('span', { class: 'acc-chevron' }, chevEl)),
          isOpen ? bodyEl : null);
      }));
      dndStop = enablePointerReorder(listWrap, {
        itemSelector: '.accordion-row',
        handleSelector: '.drag-handle',
        onMove: move,
      });
      this._trackDnd(dndStop);
    };
    render();
    wrap.replaceChildren(
      listWrap,
      h('div', {}, h('button', {
        class: 'btn', type: 'button',
        onClick: () => {
          const idx = arr.length;
          this._markDirty();
          arr.push(make());
          this._openRowKeys.add(`${groupKey}:${idx}:`);
          render();
        },
      }, icon('mdi:plus'), addLabel)),
    );
    return wrap;
  }

  _miniBtn(ic, label, disabled, onClick) {
    return h('button', {
      class: 'mini-btn', type: 'button', 'aria-label': label, title: label, disabled,
      onClick: (e) => { onClick?.(e); },
    }, icon(ic));
  }

  _title(text) { return h('h3', { class: 'section-title' }, text); }
  _hint(text) { return h('div', { class: 'hint' }, text); }

  // ═══════════ TAB 1: Räume & Kacheln ═══════════
  _tabRooms() {
    const roomsListWrap = h('div', { class: 'reorder-items' });
    const moveRoom = (from, to) => {
      if (from < 0 || to < 0 || from >= this.rooms.length || to >= this.rooms.length || from === to) return;
      const [moved] = this.rooms.splice(from, 1);
      this._markDirty();
      this.rooms.splice(to, 0, moved);
      this._renderBody(true);
    };

    const expandLabel = (mode) => EXPAND_OPTIONS.find(([v]) => v === mode)?.[1] || 'Eingeklappt';

    this.rooms.forEach((room, ri) => {
      const rc = (this.draft.rooms[room.area_id] ||= {});
      rc.name ??= room.name;
      rc.icon ??= room.icon || 'mdi:home-outline';
      rc.expanded ||= room.mode || 'collapsed';
      rc.expanded_users ||= [...(room.expanded_users || [])];
      rc.user_expanded ||= clone(room.user_expanded || {});
      rc.visible_users ||= [...(room.visible_users || [])];
      rc.sensor_prefs ||= clone(room.sensor_prefs || {});

      const isOpen = this._openRoomIds.has(room.area_id);
      const isUnassigned = room.area_id === '__none__';

      const iconNode = icon(rc.icon || room.icon || 'mdi:home-outline');
      const titleNode = h('div', { class: 'row-title' }, rc.name || room.name);
      const userOverrideCount = Object.keys(rc.user_expanded || {}).length;
      const summaryParts = [
        expandLabel(rc.expanded),
        `${room.tiles.length} Kacheln`,
        ...(userOverrideCount ? [`${userOverrideCount} Benutzer-Regel${userOverrideCount > 1 ? 'n' : ''}`] : []),
      ];
      const summaryNode = h('div', { class: 'room-acc-summary' }, summaryParts.join(' · '));

      const card = h('div', { class: `row-card room-acc-card${isOpen ? ' open' : ''}`, 'data-reorder-item': '' });
      const head = h('div', {
        class: 'row-head room-acc-head',
        onClick: () => {
          if (this._openRoomIds.has(room.area_id)) this._openRoomIds.delete(room.area_id);
          else this._openRoomIds.add(room.area_id);
          this._renderBody(true);
        },
      },
        h('span', { class: 'drag-handle', title: 'Raum ziehen', onClick: (e) => e.stopPropagation() }, icon('mdi:drag')),
        h('div', { class: 'room-acc-icon' }, iconNode),
        h('div', { class: 'acc-title-wrap' }, titleNode, summaryNode),
        this._miniBtn('mdi:arrow-up', 'Raum nach oben', ri === 0, (e) => { e.stopPropagation(); moveRoom(ri, ri - 1); }),
        this._miniBtn('mdi:arrow-down', 'Raum nach unten', ri === this.rooms.length - 1, (e) => { e.stopPropagation(); moveRoom(ri, ri + 1); }),
        h('button', {
          class: 'acc-chevron', type: 'button', 'aria-expanded': String(isOpen),
          'aria-label': rc.name || room.name,
        }, icon('mdi:chevron-down')));

      card.append(head);

      if (isOpen) {
        const form = this._track(new RoomSettingsForm({
          hass: this.hass,
          roomSpec: room,
          roomConfig: rc,
          users: this.users,
          onNameChange: (val) => {
            room.name = val || room.origName;
            titleNode.textContent = room.name;
          },
          onIconChange: (ic) => {
            room.icon = ic;
            iconNode.setAttribute('icon', ic);
          },
          onChange: () => {
            this._markDirty();
            const ov = Object.keys(rc.user_expanded || {}).length;
            summaryNode.textContent = [
              expandLabel(rc.expanded),
              `${room.tiles.length} Kacheln`,
              ...(ov ? [`${ov} Benutzer-Regel${ov > 1 ? 'n' : ''}`] : []),
            ].join(' · ');
          },
        }));

        // Tile reorder + visibility
        const tilesListWrap = h('div', { class: 'reorder-items sub-tiles-list' });
        let tileDndStop = null;
        const moveTile = (from, to) => {
          if (from < 0 || to < 0 || from >= room.tiles.length || to >= room.tiles.length || from === to) return;
          const [t] = room.tiles.splice(from, 1);
          this._markDirty();
          room.tiles.splice(to, 0, t);
          renderTiles();
        };

        const renderTiles = () => {
          tileDndStop?.();
          tileDndStop = null;
          tilesListWrap.replaceChildren(...room.tiles.map((t, ti) => {
            const tileKey = `tile:${room.area_id}:${t.key}`;
            const usersOpen = this._openRowKeys.has(tileKey);
            return h('div', {
              class: `sub-tile-card${t.hidden ? ' is-hidden' : ''}`,
              'data-reorder-item': '',
            },
              h('div', { class: 'sub-tile' },
                h('span', { class: 'drag-handle small', title: 'Kachel ziehen' }, icon('mdi:drag')),
                h('div', { class: 'st-name' },
                  t.name || t.entity_id,
                  h('div', { class: 'st-id' }, `${t.entity_id}${t.users.length ? ` · ${t.users.length} Benutzer` : ''}`)),
                this._miniBtn('mdi:arrow-up', 'Hoch', ti === 0, () => moveTile(ti, ti - 1)),
                this._miniBtn('mdi:arrow-down', 'Runter', ti === room.tiles.length - 1, () => moveTile(ti, ti + 1)),
                this._miniBtn('mdi:account-multiple-outline', 'Benutzer-Sichtbarkeit', false, () => {
                  if (this._openRowKeys.has(tileKey)) this._openRowKeys.delete(tileKey);
                  else this._openRowKeys.add(tileKey);
                  renderTiles();
                }),
                this._miniBtn(t.hidden ? 'mdi:eye-off' : 'mdi:eye', t.hidden ? 'Einblenden' : 'Ausblenden', false,
                  () => { t.hidden = !t.hidden; this._markDirty(); renderTiles(); })),
              usersOpen ? h('div', { class: 'sub-tile-users' }, this._usersField(t.users, 'Sichtbar für')) : null);
          }));
          tileDndStop = this._trackDnd(enablePointerReorder(tilesListWrap, {
            itemSelector: '.sub-tile-card',
            handleSelector: '.drag-handle',
            onMove: moveTile,
          }));
        };
        if (room.tiles.length) renderTiles();

        const deleteRoomBtn = !isUnassigned ? h('div', { class: 'room-acc-footer' },
          h('button', {
            type: 'button',
            class: 'btn danger small',
            onClick: async () => {
              const conf = await showConfirmDialog(this.el, {
                title: 'Raum löschen?',
                message: `Raum „${room.name}“ löschen? Die Geräte bleiben unter „Nicht zugeordnet“ erhalten.`,
                confirmLabel: 'Löschen',
                danger: true,
              });
              if (!conf) return;
              try {
                try {
                  await this.hass.callWS({ type: 'smarthome_companion/dashboard/room_delete', area_id: room.area_id });
                } catch (wsErr) {
                  if (/unknown_command|not found|unknown command/i.test(String(wsErr?.code || wsErr?.message || wsErr))) {
                    await this.hass.callWS({ type: 'config/area_registry/delete', area_id: room.area_id });
                  } else throw wsErr;
                }
                this.rooms = this.rooms.filter((r) => r.area_id !== room.area_id);
                delete this.draft.rooms[room.area_id];
                this._openRoomIds.delete(room.area_id);
                this._renderBody(true);
                showToast(this.el, 'Raum gelöscht');
              } catch (err) {
                showToast(this.el, `Fehler: ${err?.message || err}`, { error: true });
              }
            },
          }, icon('mdi:delete-outline'), 'Raum löschen')) : null;

        card.append(h('div', { class: 'room-acc-body' },
          form.el,
          h('div', { class: 'section-title' }, `Kacheln in „${room.name}“ (${room.tiles.length})`),
          room.tiles.length
            ? h('div', { class: 'hint' }, 'Die Reihenfolge gilt innerhalb der jeweiligen Gerätekategorie.')
            : h('div', { class: 'hint' }, 'Keine Kacheln in diesem Raum'),
          room.tiles.length ? tilesListWrap : null,
          deleteRoomBtn));
      }

      roomsListWrap.append(card);
    });

    this._trackDnd(enablePointerReorder(roomsListWrap, {
      itemSelector: '.room-acc-card',
      handleSelector: '.room-acc-head > .drag-handle',
      onMove: moveRoom,
    }));

    // Zusatz-Kacheln integrated directly below rooms
    this.draft.extra_tiles ||= [];
    const resolveAreaIcon = (area) => (
      this.draft.rooms?.[area.area_id]?.icon
      || this.rooms.find((r) => r.area_id === area.area_id)?.icon
      || area.icon
      || 'mdi:home-outline'
    );
    const areaOptions = [
      ['', 'Automatisch', 'mdi:auto-fix'],
      ...this.areas.map((a) => [a.area_id, a.name, resolveAreaIcon(a)]),
    ];

    return [
      this._title('Räume & Kacheln'),
      this._hint('Öffne einen Raum, um Sensoren und Sichtbarkeit zu ändern. Zum Sortieren ziehen oder die Pfeile nutzen.'),
      roomsListWrap,
      this._title('Zusätzliche Kacheln'),
      this._hint('Füge Helfer, Skripte oder Klima-Entitäten hinzu und ordne sie einem Raum zu.'),
      this._list(this.draft.extra_tiles, {
        groupKey: 'extra',
        rowTitle: (e) => e.name || e.entity_id || 'Neue Kachel',
        rowSub: (e) => e.entity_id || 'Noch keine Entität gewählt',
        make: () => ({ entity_id: '', area_id: '' }),
        fields: (e) => [
          this._entity(e, 'entity_id', 'Entität'),
          this._select(e, 'area_id', 'Raum', areaOptions, ''),
          this._text(e, 'name', 'Anzeigename (optional)'),
          this._icon(e, 'icon', 'Icon (optional)'),
        ],
        addLabel: 'Kachel hinzufügen',
      }),
    ];
  }

  // ═══════════ TAB 2: Startseite ═══════════
  _badgePreviewEl(b) {
    const chip = h('span', { class: 'badge-preview-chip' });
    const refresh = () => {
      const st = b.entity_id ? this.hass?.states?.[b.entity_id] : null;
      const rawCol = resolveColor(b.color) || 'var(--cd-accent)';
      const col = /^(?:#[0-9a-fA-F]{3,8}|var\(--[a-zA-Z0-9_-]+\)|rgb\([^;{}]+\))$/.test(String(rawCol).trim())
        ? String(rawCol).trim()
        : 'var(--cd-accent)';
      const ic = b.icon || st?.attributes?.icon || 'mdi:tag-outline';
      const label = b.name || st?.attributes?.friendly_name || b.entity_id || 'Status-Badge';
      const showName = b.show_name !== false;
      const showState = b.show_state !== false;
      const valText = st ? `${st.state}${st.attributes?.unit_of_measurement ? ` ${st.attributes.unit_of_measurement}` : ''}` : 'Aktiv';
      const parts = [];
      if (showName) parts.push(label);
      if (showState) parts.push(valText);
      chip.style.setProperty('--badge-color', col);
      chip.style.borderColor = `color-mix(in srgb, ${col} 35%, transparent)`;
      chip.replaceChildren(
        h('span', { style: { color: col, display: 'inline-flex' } }, icon(ic)),
        h('span', {}, parts.join(' · ') || label),
      );
    };
    refresh();
    return { el: chip, refresh };
  }

  _tabHome() {
    const d = this.draft;
    d.badges ||= [];
    d.light_counter ||= { enabled: true, show_zero: true };
    if (d.light_counter.enabled === undefined) d.light_counter.enabled = true;
    if (d.light_counter.show_zero === undefined) d.light_counter.show_zero = true;
    d.greetings ||= {};
    if (d.greetings.morning === undefined) d.greetings.morning = 'Guten Morgen';
    if (d.greetings.day === undefined) d.greetings.day = 'Guten Tag';
    if (d.greetings.evening === undefined) d.greetings.evening = 'Guten Abend';

    return [
      this._title('Begrüßung'),
      this._hint('Die Startseite zeigt je nach Tageszeit einen anderen Gruß.'),
      h('div', { class: 'fields' },
        this._text(d.greetings, 'morning', 'Morgens (05:00 – 11:00)', { placeholder: 'Guten Morgen' }),
        this._text(d.greetings, 'day', 'Tagsüber (11:00 – 18:00)', { placeholder: 'Guten Tag' }),
        this._text(d.greetings, 'evening', 'Abends (18:00 – 05:00)', { placeholder: 'Guten Abend' })),

      this._title('Lichtzähler'),
      this._hint('Zählt alle eingeschalteten Leuchten, die du eingerichtet hast.'),
      h('div', { class: 'fields' },
        this._check(d.light_counter, 'enabled', 'Lichtzähler anzeigen'),
        this._check(d.light_counter, 'show_zero', 'Auch anzeigen, wenn 0 Lichter an sind')),

      this._title('Statusanzeigen'),
      this._hint('Diese Anzeigen erscheinen unter der Begrüßung.'),
      this._list(d.badges, {
        groupKey: 'badge',
        rowTitle: (b) => b.name || this.hass?.states?.[b.entity_id]?.attributes?.friendly_name || b.entity_id || 'Neues Badge',
        rowSub: (b) => {
          const tapLabels = { 'more-info': 'Details', navigate: 'Ansicht', service: 'Dienst', none: 'Keine Aktion' };
          return `${b.entity_id || 'Keine Entität'} · ${tapLabels[b.tap || 'more-info'] || 'Details'}`;
        },
        make: () => ({ entity_id: '', show_name: true, show_state: true, tap: 'more-info', visible_when: 'always' }),
        fields: (b, rerender) => {
          const tapMode = b.tap || 'more-info';
          const visMode = b.visible_when || 'always';
          const prev = this._badgePreviewEl(b);
          const previewBox = h('div', {
            style: {
              gridColumn: '1 / -1',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: '10px',
              padding: '8px 12px',
              borderRadius: '10px',
              background: 'rgba(128,128,128,0.08)',
            },
          },
            h('span', { class: 'acc-sub', style: { fontWeight: '600' } }, 'Live-Vorschau'),
            prev.el);
          const nameField = this._text(b, 'name', 'Anzeigename');
          nameField.querySelector('input')?.addEventListener('input', () => prev.refresh());
          return [
            previewBox,
            this._entity(b, 'entity_id', 'Entität'),
            nameField,
            this._icon(b, 'icon', 'Icon'),
            this._color(b, 'color', 'Akzentfarbe'),
            this._check(b, 'show_name', 'Name anzeigen', () => prev.refresh()),
            this._check(b, 'show_state', 'Status anzeigen', () => prev.refresh()),
            this._select(b, 'tap', 'Bei Tipp', TAP_OPTIONS, 'more-info', () => rerender()),
            ...(tapMode === 'navigate' ? [this._navPathField(b, 'path', 'Ziel-Ansicht')] : []),
            ...(tapMode === 'service' ? [this._serviceField(b, 'service', 'Dienst')] : []),
            this._select(b, 'visible_when', 'Sichtbarkeit', VISIBLE_OPTIONS, 'always', () => rerender()),
            ...(visMode !== 'always' ? [this._text(b, 'visible_value', 'Vergleichswert', { placeholder: '0 / unavailable, off' })] : []),
          ];
        },
        addLabel: 'Badge hinzufügen',
      }),
    ];
  }

  // ═══════════ TAB 3: Infos & Dienste ═══════════
  _tabInfos() {
    const d = this.draft;
    d.warning ||= {};
    d.announce ||= {};
    d.announce.chips ||= [];
    d.trash ||= {};
    d.trash.patterns ||= [];
    d.trash.calendar_entities ||= [];
    d.views ||= {};
    const moreCfg = (d.views.more ||= {});

    return [
      this._title('Müllkalender'),
      this._hint('Wähle die Kalender für die Abholtermine und passe die Tonnenfarben an.'),
      h('div', { class: 'fields' },
        this._multiEntity(d.trash, 'calendar_entities', 'Kalender-Entitäten', {
          domain: 'calendar',
          placeholder: 'Kalender suchen...',
          emptyText: 'Noch kein Kalender verknüpft',
        }),
        this._text(d.trash, 'next_days', 'Vorschau (Tage)', { type: 'number' })),
      this._list(d.trash.patterns, {
        groupKey: 'trash',
        rowTitle: (p) => p.pattern || 'Tonne',
        rowSub: (p) => `Farbe: ${p.color || 'grey'}`,
        make: () => ({ pattern: '', icon: 'mdi:trash-can-outline', color: 'grey', picture: '' }),
        fields: (p) => {
          const previewWrap = h('div', { class: 'trash-preview-box' }, renderTrashBin(p.color || 'grey', 42));
          const colorField = this._track(new ColorPicker({
            value: p.color || 'grey',
            label: 'Farbe',
            allowAuto: false,
            onChange: (val) => {
              this._markDirty();
              p.color = val || 'grey';
              previewWrap.replaceChildren(renderTrashBin(p.color, 42));
            },
          }));
          return [
            this._text(p, 'pattern', 'Termin-Muster'),
            this._field('Farbe', colorField.el),
            this._icon(p, 'icon', 'Fallback-Icon'),
            this._text(p, 'picture', 'Eigenes Bild (optional)', { placeholder: '/local/custom-icons/...' }),
            this._field('Tonnen-Vorschau', previewWrap),
          ];
        },
        addLabel: 'Tonne hinzufügen',
      }),

      this._title('Wetter & Außentemperatur'),
      this._hint('Für die automatische Erkennung die Felder leer lassen.'),
      h('div', { class: 'fields' },
        this._entity(moreCfg, 'weather_entity', 'Wetter-Entität', { domain: 'weather' }),
        this._entity(moreCfg, 'temp_entity', 'Außentemperatur-Sensor', { domain: 'sensor' })),

      this._title('Wetterwarnung'),
      h('div', { class: 'fields' },
        this._entity(d.warning, 'entity_id', 'Warnstufen-Sensor', { domain: 'sensor' }),
        this._text(d.warning, 'headline_attribute', 'Attribut für Überschrift', { placeholder: 'warning_1_headline' }),
        this._navPathField(d.warning, 'path', 'Pfad bei Tipp')),
      this._hint('Wetterwarnungen erscheinen ab Stufe 1. Rauchmelder bleiben immer aktiv.'),

      this._title('Ankündigung'),
      h('div', { class: 'fields' },
        this._entity(d.announce, 'entity_id', 'Skript / Entität', { domain: ['script', 'automation', 'input_boolean'] }),
        this._text(d.announce, 'name', 'Anzeigename'),
        this._icon(d.announce, 'icon', 'Icon'),
        this._entity(d.announce, 'chips_visible_entity', 'Chip-Verfügbarkeit (Sensor)', { domain: 'sensor' })),
      this._list(d.announce.chips, {
        groupKey: 'achip',
        rowTitle: (c) => this.hass?.states?.[c.entity_id]?.attributes?.friendly_name || c.entity_id || 'Chip',
        make: () => ({ entity_id: '', icon: '' }),
        fields: (c) => [this._entity(c, 'entity_id', 'Entität'), this._icon(c, 'icon', 'Icon')],
        addLabel: 'Chip hinzufügen',
      }),
    ];
  }

  // ═══════════ TAB 4: Navigation & Design ═══════════
  _tabNavAndDesign() {
    this.draft.nav ||= [];
    this.draft.views ||= {};
    if (!['small', 'medium', 'large'].includes(this.draft.ui_scale)) {
      this.draft.ui_scale = 'medium';
    }
    if (this.draft.sidebar_pin_top === undefined) {
      this.draft.sidebar_pin_top = true;
    }
    const viewsCfg = this.draft.views;
    const presets = (this.draft.color_presets ||= []);

    const SCALE_CHOICES = [
      ['small', 'Klein', 'Kompakt · mehr Übersicht'],
      ['medium', 'Mittel', 'Standard · ausgewogen'],
      ['large', 'Groß', 'Größere Schrift & Icons'],
    ];
    const scaleRow = h('div', { class: 'scale-options', role: 'group', 'aria-label': 'Dashboard-Skalierung' });
    const renderScaleRow = () => scaleRow.replaceChildren(...SCALE_CHOICES.map(([val, title, sub]) => {
      const selected = this.draft.ui_scale === val;
      return h('button', {
        type: 'button',
        class: `scale-card${selected ? ' selected' : ''}`,
        ...(selected ? { 'data-selected': '' } : {}),
        onClick: () => {
          this.draft.ui_scale = val;
          this._markDirty();
          renderScaleRow();
        },
      },
      icon('mdi:format-size'),
      h('div', { class: 'scale-card-title' }, title),
      h('div', { class: 'scale-card-sub' }, sub));
    }));
    renderScaleRow();

    // Built-in theme views configuration cards (collapsible accordions to keep mobile & desktop clean)
    const viewCards = BUILTIN_VIEWS.filter((v) => v.id !== 'overview').map((v) => {
      const vc = (viewsCfg[v.id] ||= {});
      if (vc.enabled === undefined) vc.enabled = true;
      vc.users ||= [];
      const rowKey = `view:${v.id}`;
      const isOpen = this._openRowKeys.has(rowKey);
      const row = h('div', { class: `row-card accordion-row${isOpen ? ' open' : ''}` });
      const head = h('div', {
        class: 'row-head acc-toggle-head',
        onClick: (e) => {
          if (e.target.closest('label.field.check, input')) return;
          if (this._openRowKeys.has(rowKey)) this._openRowKeys.delete(rowKey);
          else this._openRowKeys.add(rowKey);
          this._renderBody(true);
        },
      },
      h('div', { class: 'room-acc-icon', style: { color: v.color } }, icon(v.icon)),
      h('div', { class: 'acc-title-wrap' },
        h('div', { class: 'row-title' }, v.label),
        h('div', { class: 'acc-sub' }, v.desc)),
      h('span', {
        class: 'badge-tag',
        style: vc.enabled ? { color: '#10b981' } : { color: 'var(--cd-secondary)' },
      }, vc.enabled ? 'Aktiv' : 'Aus'),
      h('span', { class: 'acc-chevron' }, icon('mdi:chevron-down')));
      row.appendChild(head);
      if (isOpen) {
        row.appendChild(h('div', { class: 'fields' },
          this._check(vc, 'enabled', 'Ansicht aktiviert', () => this._renderBody(true)),
          ...(v.id === 'auto' ? [
            this._text(vc, 'plate', 'Kennzeichen (optional)', { placeholder: 'XX-AB-123' }),
            this._text(vc, 'entity_prefix', 'Entitäten-Präfix (optional)', { placeholder: 'z. B. bmw / cardata' }),
            this._text(vc, 'webview_url', 'Fahrzeug-Webansicht URL (optional)', { placeholder: 'https://...' }),
          ] : []),
          ...(v.id === 'security' ? [
            this._entity(vc, 'alarm_entity', 'Alarmanlage (optional)', { domain: 'alarm_control_panel' }),
            this._multiEntity(vc, 'camera_entities', 'Kameras (optional)', { domain: 'camera' }),
            this._text(vc, 'battery_threshold', 'Batteriewarnung Schwellwert (%)', { placeholder: '20' }),
          ] : []),
          ...(v.id === 'solar' ? [
            this._entity(vc, 'pv_entity', 'PV-Leistung (optional)', { domain: 'sensor' }),
            this._entity(vc, 'house_entity', 'Hausverbrauch (optional)', { domain: 'sensor' }),
            this._entity(vc, 'soc_entity', 'Batterie-Ladestand (optional)', { domain: 'sensor' }),
            this._entity(vc, 'grid_import_entity', 'Netzbezug (optional)', { domain: 'sensor' }),
            this._entity(vc, 'grid_export_entity', 'Einspeisung (optional)', { domain: 'sensor' }),
          ] : []),
          ...(v.id === 'blinds' ? [
            this._entity(vc, 'facade_east_entity', 'Fassade Ost (optional)', { domain: 'sensor' }),
            this._entity(vc, 'facade_south_entity', 'Fassade Süd (optional)', { domain: 'sensor' }),
            this._entity(vc, 'facade_west_entity', 'Fassade West (optional)', { domain: 'sensor' }),
          ] : []),
          ...(v.id === 'printer3d' ? [
            this._entity(vc, 'light_entity', 'Drucker-Licht (optional)', { domain: 'light' }),
            this._text(vc, 'entity_prefix', 'Drucker-Präfix (optional)', { placeholder: '3dprinter_a1mini' }),
          ] : []),
          ...(v.id === 'more' ? [
            this._entity(vc, 'router_entity', 'Router-Status (optional)', { domain: 'binary_sensor' }),
          ] : []),
          this._usersField(vc.users, 'Sichtbar für')));
      }
      return row;
    });

    const toHex = (rgb) => `#${rgb.map((v) => Math.max(0, Math.min(255, v)).toString(16).padStart(2, '0')).join('')}`;
    const fromHex = (hex) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
    const colorWrap = h('div', { class: 'user-chips', style: { gap: '10px' } });
    const renderColors = () => colorWrap.replaceChildren(
      ...presets.map((rgb, i) => h('div', { class: 'color-preset-pill' },
        h('input', {
          type: 'color',
          class: 'color-preset-swatch-input',
          value: toHex(rgb),
          'aria-label': `Farbe ${i + 1}`,
          onInput: (e) => { presets[i] = fromHex(e.target.value); this._syncFooter(); },
        }),
        this._miniBtn('mdi:close', 'Entfernen', false, () => { presets.splice(i, 1); this._markDirty(); renderColors(); }))),
      h('button', { class: 'btn', type: 'button', onClick: () => { presets.push([255, 160, 60]); this._markDirty(); renderColors(); } }, icon('mdi:plus'), 'Farbe'));
    renderColors();

    return [
      this._title('Darstellung & Skalierung'),
      this._hint('Passt Schrift, Symbole und Abstände im gesamten Dashboard an.'),
      scaleRow,

      this._title('Seitenleiste'),
      this._hint('Zeigt das Dashboard für alle als ersten Eintrag an.'),
      h('div', { class: 'row-card' },
        this._check(this.draft, 'sidebar_pin_top', 'Dashboard an erster Stelle anzeigen')),

      this._title('Bevorzugter Funkweg'),
      this._hint('Bei Ausfall wechselt das Gerät automatisch den Funkweg. Im Assistenten kannst du für jedes Gerät eine Ausnahme festlegen.'),
      h('div', { class: 'row-card' },
        this._field('Standard-Funkweg', this._track(new CustomDropdown({
          options: [
            { value: 'zigbee', label: 'Zigbee (Standard)', icon: 'mdi:zigbee' },
            { value: 'matter', label: 'Matter / Thread', icon: 'mdi:hub' },
            { value: 'wlan', label: 'WLAN', icon: 'mdi:wifi' },
          ],
          value: this.hybridPreferredProtocol || 'zigbee',
          onChange: (val) => { this.hybridPreferredProtocol = val || 'zigbee'; this._markDirty(); },
        })).el)),

      this._title('Untere Navigationsleiste'),
      this._hint('Ziehe die Einträge in die gewünschte Reihenfolge oder nutze die Pfeile.'),
      this._list(this.draft.nav, {
        groupKey: 'nav',
        rowTitle: (n) => n.name || n.view || 'Button',
        rowSub: (n) => {
          const def = BUILTIN_VIEWS.find((v) => v.id === n.view);
          return def ? `Ansicht: ${def.label}` : (n.view || 'Ansicht wählen');
        },
        make: () => ({ name: '', icon: 'mdi:shield-home', view: 'security', path: 'companion:security' }),
        fields: (n, rerender) => {
          const legacyMatch = typeof n.path === 'string' ? n.path.match(/^\/lovelace\/([a-z0-9_]+)/i) : null;
          const curView = n.view || (n.path?.startsWith('companion:') ? n.path.slice('companion:'.length) : legacyMatch?.[1]) || VIEW_NAV_CHOICES[0]?.[0]?.slice('companion:'.length) || 'security';
          const targetObj = { sel: `companion:${curView}` };
          const viewSel = this._track(new CustomDropdown({
            options: VIEW_NAV_CHOICES.map(([v, l]) => ({ value: v, label: l })),
            value: targetObj.sel,
            onChange: (val) => {
              if (val.startsWith('companion:')) {
                this._markDirty();
                n.view = val.slice('companion:'.length);
                n.path = val;
              }
              rerender();
            },
          }));
          return [
            this._text(n, 'name', 'Beschriftung (leer = Nur Icon)'),
            this._icon(n, 'icon', 'Icon'),
            this._field('Ziel-Ansicht', viewSel.el),
          ];
        },
        addLabel: 'Navigations-Button hinzufügen',
      }),

      this._title('Ansichten'),
      this._hint('Lege fest, welche Ansichten unter „Mehr“ erscheinen und welche Entitäten sie verwenden.'),
      ...viewCards,

      this._title('Lichtfarben'),
      this._hint('Diese Farben stehen bei farbigen Leuchten zur Schnellauswahl.'),
      colorWrap,
    ];
  }

  // ═══════════ TAB 6: Automatisierungen (Schalter & Taster) ═══════════
  _tabAutomations() {
    const view = this._track(new ManagedAutomationsView({
      hass: this.hass,
      toastAnchor: this.el,
      embedded: true,
    }));
    return [
      this._title('Automatisierungen'),
      h('div', { class: 'inline-notice' },
        icon('mdi:information-outline'),
        h('span', {}, 'Änderungen werden direkt in Home Assistant gespeichert.')),
      view.el,
    ];
  }

  // ═══════════ TAB 5: Geräte & Gruppen ═══════════
  _tabDevices() {
    const wrap = h('div', { class: 'settings-devices-tab' });
    this._renderDevicesTab(wrap);
    return [
      this._title('Geräte & Gruppen'),
      h('div', { class: 'inline-notice' },
        icon('mdi:information-outline'),
        h('span', {}, 'Änderungen an Geräten und Gruppen werden sofort gespeichert.')),
      wrap,
    ];
  }

  async _renderDevicesTab(wrap) {
    wrap.replaceChildren(h('div', { class: 'empty' }, icon('mdi:loading'), h('div', { style: { marginTop: '8px' } }, 'Geräte werden geladen …')));
    try {
      const [setup, devs, areas] = await Promise.all([
        this.hass.callWS({ type: 'smarthome_companion/devices/get' }),
        this.hass.callWS({ type: 'config/device_registry/list' }),
        this.hass.callWS({ type: 'config/area_registry/list' }),
      ]);
      const configuredMap = setup?.devices || {};
      const groupsMap = setup?.groups || {};
      const hiddenHybridDevs = new Set(setup?.hidden_hybrid_device_ids || []);
      const devList = devs || [];
      const areaMap = new Map((areas || []).map((a) => [a.area_id, a.name]));

      const configuredIds = Object.keys(configuredMap).filter((id) => !hiddenHybridDevs.has(id));
      if (!configuredIds.length && !Object.keys(groupsMap).length) {
        wrap.replaceChildren(
          h('div', { class: 'empty' },
            icon('mdi:devices'),
            h('div', { style: { fontWeight: '600', margin: '8px 0 4px' } }, 'Keine Geräte eingerichtet'),
            h('div', { class: 'hint' }, 'Erstes Gerät über Assistent einrichten'),
            h('div', { style: { marginTop: '14px' } },
              h('button', {
                class: 'btn primary', type: 'button',
                onClick: () => this._close(() => this.onOpenDevice?.(null)),
              }, icon('mdi:plus-circle-outline'), 'Gerät einrichten'))),
        );
        return;
      }

      let searchQ = '';
      const listEl = h('div', { class: 'device-list', style: { marginTop: '12px' } });

      const updateList = () => {
        const filtered = configuredIds.filter((id) => {
          const cfg = configuredMap[id];
          const dev = devList.find((d) => d.id === id);
          const name = (cfg.custom_name || dev?.name_by_user || dev?.name || '').toLowerCase();
          const area = (areaMap.get(cfg.area_id || dev?.area_id) || '').toLowerCase();
          const mfg = (dev?.manufacturer || '').toLowerCase();
          const model = (dev?.model || '').toLowerCase();
          return !searchQ || name.includes(searchQ) || area.includes(searchQ) || mfg.includes(searchQ) || model.includes(searchQ);
        });

        const filteredGroups = Object.values(groupsMap).filter((g) => {
          const gName = (g.name || '').toLowerCase();
          const area = (areaMap.get(g.area_id) || '').toLowerCase();
          return !searchQ || gName.includes(searchQ) || area.includes(searchQ);
        });

        if (!filtered.length && !filteredGroups.length) {
          listEl.replaceChildren(h('div', { class: 'empty' }, icon('mdi:magnify'), h('div', {}, 'Keine Treffer')));
          return;
        }

        const groups = new Map();
        for (const id of filtered) {
          const cfg = configuredMap[id];
          const dev = devList.find((d) => d.id === id);
          const areaName = areaMap.get(cfg?.area_id || dev?.area_id) || 'Ohne Raum';
          if (!groups.has(areaName)) groups.set(areaName, []);
          groups.get(areaName).push(id);
        }
        for (const g of filteredGroups) {
          const areaName = areaMap.get(g.area_id) || 'Ohne Raum';
          if (!groups.has(areaName)) groups.set(areaName, []);
        }

        const sortedGroupNames = Array.from(groups.keys()).sort((a, b) => {
          if (a === 'Ohne Raum') return 1;
          if (b === 'Ohne Raum') return -1;
          return a.localeCompare(b);
        });

        const sections = sortedGroupNames.map((areaName) => {
          const ids = groups.get(areaName) || [];
          ids.sort((aId, bId) => {
            const nameA = (configuredMap[aId]?.custom_name || devList.find((d) => d.id === aId)?.name_by_user || devList.find((d) => d.id === aId)?.name || '').toLowerCase();
            const nameB = (configuredMap[bId]?.custom_name || devList.find((d) => d.id === bId)?.name_by_user || devList.find((d) => d.id === bId)?.name || '').toLowerCase();
            return nameA.localeCompare(nameB);
          });

          const roomGroups = filteredGroups.filter((g) => (areaMap.get(g.area_id) || 'Ohne Raum') === areaName);
          const groupCards = roomGroups.map((g) => createGroupCard({
            group: g,
            onEdit: () => this._close(() => this.onOpenGroup?.(g.id)),
            onDelete: async () => {
              const conf = await showConfirmDialog(this.el, {
                title: 'Gruppe auflösen?',
                message: `Gruppe „${g.name}“ auflösen? Die Geräte bleiben erhalten.`,
                confirmLabel: 'Auflösen',
                danger: true,
              });
              if (!conf) return;
              try {
                await this.hass.callWS({ type: 'smarthome_companion/groups/delete', group_id: g.id });
                delete groupsMap[g.id];
                showToast(this.el, 'Gruppe aufgelöst');
                if (!configuredIds.length && !Object.keys(groupsMap).length) this._renderDevicesTab(wrap);
                else preserveScroll(this.body, updateList);
              } catch (err) {
                showToast(this.el, `Fehler: ${err.message || err}`, { error: true });
              }
            },
          }));

          const cards = ids.map((id) => {
            const cfg = configuredMap[id];
            const dev = devList.find((d) => d.id === id);
            const name = cfg.custom_name || dev?.name_by_user || dev?.name || 'Unbenanntes Gerät';
            const mfg = [dev?.manufacturer, dev?.model].filter(Boolean).join(' · ');
            const cat = DEVICE_CATEGORIES.find((c) => c.id === cfg.category);
            const catName = cat?.name || cfg.category;
            const catIcon = cat?.icon || 'mdi:devices';
            const catColor = cat?.color || 'var(--cd-accent)';

            return h('div', { class: 'device-card' },
              h('div', { class: 'd-icon', style: { color: catColor } }, icon(catIcon)),
              h('div', { class: 'd-info' },
                h('div', { class: 'd-name' }, name),
                h('div', { class: 'd-meta' },
                  mfg ? h('span', { class: 'd-mfg' }, mfg) : null,
                  h('span', { class: 'badge-tag category', style: { '--badge-cat-color': catColor } }, icon(catIcon), catName))),
              h('div', { class: 'device-card-actions' },
                h('button', {
                  class: 'btn secondary small', type: 'button', title: 'Gerät bearbeiten', 'aria-label': 'Bearbeiten',
                  onClick: () => this._close(() => this.onOpenDevice?.(id)),
                }, icon('mdi:pencil'), h('span', {}, 'Bearbeiten')),
                h('button', {
                  class: 'icon-btn danger', type: 'button', title: 'Einrichtung aufheben', 'aria-label': 'Einrichtung aufheben',
                  onClick: async () => {
                    const conf = await showConfirmDialog(this.el, {
                      title: 'Einrichtung aufheben?',
                      message: `Einrichtung für „${name}“ aufheben? Das Gerät bleibt in Home Assistant erhalten.`,
                      confirmLabel: 'Aufheben',
                      danger: true,
                    });
                    if (!conf) return;
                    try {
                      await this.hass.callWS({ type: 'smarthome_companion/devices/remove', device_id: id });
                      delete configuredMap[id];
                      const idx = configuredIds.indexOf(id);
                      if (idx >= 0) configuredIds.splice(idx, 1);
                      showToast(this.el, 'Einrichtung aufgehoben');
                      if (!configuredIds.length && !Object.keys(groupsMap).length) this._renderDevicesTab(wrap);
                      else preserveScroll(this.body, updateList);
                    } catch (err) {
                      showToast(this.el, `Fehler: ${err.message || err}`, { error: true });
                    }
                  },
                }, icon('mdi:delete-outline'))));
          });

          return createDeviceRoomSection(areaName, [...groupCards, ...cards], groupCards.length + cards.length);
        });

        listEl.replaceChildren(...sections);
      };

      const searchInput = h('input', {
        type: 'text', placeholder: 'Suchen (Name, Raum, Modell)',
        onInput: (e) => { searchQ = e.target.value.toLowerCase().trim(); updateList(); },
      });
      const topRow = h('div', { class: 'devices-toolbar' },
        h('div', { class: 'search-bar' }, icon('mdi:magnify'), searchInput),
        h('button', {
          class: 'btn primary', type: 'button',
          onClick: () => this._close(() => this.onOpenDevice?.(null)),
        }, icon('mdi:plus-circle-outline'), 'Gerät einrichten'));

      updateList();
      wrap.replaceChildren(topRow, listEl);
    } catch (err) {
      wrap.replaceChildren(h('div', { class: 'empty' }, icon('mdi:alert'), h('div', {}, `Fehler: ${err.message || err}`)));
    }
  }
}

export { resolveColor };
