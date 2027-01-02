import { h, icon, showToast, showConfirmDialog } from '../lib/util.js';
import { EntityPicker } from './entity_picker.js';
import { CustomDropdown } from './custom_dropdown.js';

const routineActions = {
  toggle: 'Umschalten',
  turn_on: 'Einschalten',
  turn_off: 'Ausschalten',
  cover_open: 'Öffnen',
  cover_close: 'Schließen',
  cover_stop: 'Stoppen',
  cover_toggle: 'Rollladen umschalten',
  scene: 'Szene aktivieren',
  script: 'Skript starten',
};
const routinePress = {
  single_press: 'Einfach',
  double_press: 'Doppelt',
  triple_press: 'Dreifach',
  long_press: 'Gedrückt halten',
  long_release: 'Loslassen',
};
const routineButton = (text, glyph, click, cls = 'secondary') =>
  h('button', { type: 'button', class: 'btn ' + cls, onClick: click }, glyph ? icon('mdi:' + glyph) : null, text);
const routineRow = (glyph, name, sub, click, color = 'var(--cd-accent)') =>
  h(
    'button',
    {
      type: 'button',
      class: 'rt-row',
      onClick: click,
      style: { '--rt-color': color },
    },
    h('span', { class: 'rt-symbol' }, icon(glyph)),
    h('span', { class: 'rt-text' }, h('strong', {}, name), sub ? h('small', {}, sub) : null),
    icon('mdi:chevron-right'),
  );
const routineColors = {
  light: '#db9021',
  adaptive: '#db9021',
  presence: '#299d7b',
  night: '#8970d6',
  blinds: '#697edb',
  learn: '#299d7b',
};

export class ManagedAutomationsView {
  constructor({ hass, initialView = 'list', initialId, onDevice, toastAnchor, onHeaderChange }) {
    this.hass = hass;
    this.context = initialView === 'device' ? initialId : null;
    this.onDevice = onDevice;
    this.header = onHeaderChange;
    this.anchor = toastAnchor;
    this.page = initialView === 'create' ? 'catalog' : 'list';
    this.el = h('div', { class: 'rt' });
    this.controls = [];
    this.load();
  }
  clear() {
    for (const c of this.controls) c.destroy?.();
    this.controls = [];
  }
  destroy() {
    this.dead = true;
    this.clear();
    this.el.remove();
  }
  call(path, body = {}) {
    return this.hass.callWS({ type: 'smarthome_companion/' + path, ...body });
  }
  name(id) {
    if (!id) return '';
    return this.hass.states[id]?.attributes?.friendly_name || this.data.device_names?.[id] || id;
  }
  error(err) {
    showToast(this.anchor || this.el, err.message || String(err), { error: true });
  }
  async load() {
    this.el.replaceChildren(h('div', { class: 'hint' }, 'Automatisierungen werden geladen …'));
    try {
      this.data = await this.call('managed_automations/list');
      if (this.dead) return;
      this.templates = this.data.templates;
      if (!this.templates) throw Error('Bitte die Companion-Integration aktualisieren und neu laden.');
      this.items = [...this.data.automations, ...this.data.native];
      this.render();
    } catch (err) {
      if (!this.dead)
        this.el.replaceChildren(
          h('div', { class: 'hint' }, err.message || String(err)),
          routineButton('Erneut laden', 'refresh', () => this.load()),
        );
    }
  }
  go(page) {
    this.learning = null;
    this.page = page;
    this.draft = null;
    this.render();
  }
  render(keep = false) {
    this.clear();
    const scroller = this.el.closest('.dialog-body');
    const y = keep ? scroller?.scrollTop : 0;
    this.el.replaceChildren();
    const draftTpl = this.draft ? this.templates?.[this.draft.kind] : null;
    const title =
      this.page === 'catalog'
        ? 'Automatisierung einrichten'
        : this.draft
          ? draftTpl?.name || this.draft.name || 'Automatisierung'
          : this.context
            ? this.context.spec?.name || this.name(this.context.deviceId)
            : 'Automatisierungen';
    if (this.header) this.header(title);
    else this.el.append(h('h3', {}, title));
    if (this.page === 'catalog') this.catalog();
    else if (this.draft) this.edit();
    else this.list();
    if (scroller) scroller.scrollTop = y || 0;
  }
  catalog() {
    for (const group of ['Licht', 'Zuhause', 'Tasten']) {
      const rows = Object.entries(this.templates).filter(([, v]) => v.group === group);
      this.el.append(
        h('h4', {}, group),
        h(
          'div',
          { class: 'rt-grid' },
          ...rows.map(([key, t]) =>
            routineRow(t.icon, t.name, t.description, () => this.start(key), routineColors[key]),
          ),
        ),
      );
    }
    this.el.append(
      routineButton('Automatisierungen verwalten', 'format-list-bulleted', () => this.go('list'), 'rt-link'),
    );
  }
  list() {
    const device = this.context?.deviceId;
    if (device)
      this.el.append(routineRow('mdi:tune-variant', 'Gerät bearbeiten', null, () => this.onDevice(device)));
    if (this.context || this.items.length < 2) {
      this.query = '';
      this.area = '';
    }
    const items = this.items.filter(
      (i) => !device || i.device_ids?.includes(device) || i.entity_ids?.includes(this.context.spec?.entity_id),
    );
    this.el.append(
      h(
        'div',
        { class: 'rt-bar' },
        h('h4', {}, device ? 'Automatisierungen' : 'Eingerichtet · ' + items.length),
        routineButton('Neu', 'plus', () => this.go('catalog'), 'primary'),
      ),
    );
    const list = h('div', { class: 'rt-list' });
    const update = () => {
      list.replaceChildren();
      for (const i of items) {
        const t = this.templates?.[i.kind];
        if (!t) continue;
        const ids = (i.entity_ids || []).filter((id) => id !== i.subject);
        if (this.area && !i.area_ids?.includes(this.area)) continue;
        if (
          this.query &&
          ![i.name, t.name, ...ids.map((x) => this.name(x)), ...(i.device_ids || []).map((x) => this.name(x))]
            .join(' ')
            .toLowerCase()
            .includes(this.query)
        )
          continue;
        const summary = this.summary(i, t);
        const sub = [
          i.name === summary ? '' : summary,
          ...ids.slice(0, 2).map((x) => this.name(x)),
          i.drift_status === 'modified'
            ? 'In Home Assistant geändert'
            : i.drift_status === 'missing'
              ? 'In Home Assistant entfernt'
              : '',
        ]
          .filter(Boolean)
          .join(' · ');
        const row = routineRow(
          t.icon,
          i.name,
          sub === i.name ? null : sub,
          () => this.start(i.kind, i),
          routineColors[i.kind],
        );
        const sw = i.automation_entity
          ? this.toggle(`${i.name || t.name} aktivieren`, i.enabled, async (v, box) => {
              box.disabled = true;
              try {
                await this.hass.callService('automation', v ? 'turn_on' : 'turn_off', {
                  entity_id: i.automation_entity,
                });
                i.enabled = v;
              } catch (e) {
                box.checked = !v;
                this.error(e);
              } finally {
                box.disabled = false;
              }
            })
          : null;
        list.append(h('div', { class: 'rt-item' }, row, sw));
      }
      if (!list.childElementCount)
        list.append(
          h(
            'p',
            { class: 'hint' },
            items.length
              ? 'Keine Treffer'
              : device
                ? 'Keine Automatisierungen für dieses Gerät.'
                : 'Keine Automatisierungen.',
          ),
        );
    };
    if (items.length > 1 && !device) {
      this.el.append(
        h(
          'div',
          { class: 'rt-search' },
          h('input', {
            type: 'search',
            placeholder: 'Name oder Gerät suchen',
            value: this.query || '',
            onInput: (e) => {
              this.query = e.target.value.toLowerCase();
              update();
            },
          }),
          this.select({ '': 'Alle Räume', ...this.data.choices.area }, this.area || '', (v) => {
            this.area = v;
            update();
          }),
        ),
      );
    }
    this.el.append(list);
    update();
    if (device)
      this.el.append(
        routineButton(
          'Alle Automatisierungen',
          'format-list-bulleted',
          () => {
            this.context = null;
            this.go('list');
          },
          'rt-link',
        ),
      );
  }
  summary(item, template) {
    const v = item.inputs || {};
    const times = [];
    if (item.kind === 'light') {
      if (v.sunset_state !== 'none') times.push('Sonnenuntergang');
      if (v.sunrise_state !== 'none') times.push('Sonnenaufgang');
      for (const suffix of ['on', 'off', 'on_2', 'off_2']) {
        const time = v['fixed_time_' + suffix];
        if (v['enable_fixed_' + suffix] && time) times.push(time.slice(0, 5));
      }
    } else if (item.kind === 'presence') {
      times.push(template.fields.find((f) => f.key === 'presence_state')?.options[v.presence_state]);
    } else if (item.kind === 'night') {
      times.push(v.time_weekday?.slice(0, 5), v.time_weekend?.slice(0, 5));
    } else if (item.kind === 'blinds') {
      times.push(v.time_open?.slice(0, 5), v.time_close?.slice(0, 5));
    } else if (item.kind === 'learn') {
      times.push(
        v.signal?.topic || this.name(v.signal?.data?.device_id),
        v.signal?.command || v.signal?.data?.command || v.signal?.data?.click_type,
      );
    }
    return times.filter(Boolean).join(' · ') || template.name;
  }
  start(kind, item) {
    this.learning = null;
    this.protocol = item?.inputs?.signal?.kind || 'zha_event';
    const t = this.templates[kind];
    this.item = item;
    this.opened = new Set([t.fields[0].section]);
    this.draft = { kind, name: item?.name || t.name, inputs: JSON.parse(JSON.stringify(item?.inputs || {})) };
    const eid = this.context?.spec?.entity_id;
    for (const f of t.fields) {
      if (f.key in this.draft.inputs) continue;
      this.draft.inputs[f.key] = structuredClone(f.default ?? (f.multiple ? [] : null));
      if (
        !item &&
        eid &&
        ['target_entity', 'shutter_entity', 'target_entities', 'left_lights', 'left_switches'].includes(f.key) &&
        f.domains?.includes(eid.split('.')[0])
      )
        this.draft.inputs[f.key] = [eid];
    }
    this.page = 'edit';
    this.render();
  }
  select(options, value, onChange) {
    const ctrl = new CustomDropdown({
      options: Object.entries(options).map(([v, label]) => ({ value: v, label })),
      value: value ?? '',
      onChange,
    });
    this.controls.push(ctrl);
    return ctrl.el;
  }
  toggle(title, value, change) {
    const sw = h('span', { class: 'switch-ui', ...(value ? { 'data-active': '' } : {}) });
    return h(
      'label',
      { class: 'rt-toggle' },
      h('input', {
        type: 'checkbox',
        class: 'cd-sr-checkbox',
        'aria-label': title,
        checked: !!value,
        onChange: (e) => {
          const box = e.target;
          sw.toggleAttribute('data-active', box.checked);
          Promise.resolve(change(box.checked, box)).finally(() => sw.toggleAttribute('data-active', box.checked));
        },
      }),
      sw,
    );
  }
  picker(f, v, set) {
    const allowed = this.data.choices[f.type] || f.options;
    const multi = f.multiple,
      ids = multi ? v || [] : [];
    const change = (x) => {
      set(multi ? [...new Set([...ids, x])] : x || null);
      this.render(true);
    };
    let el;
    if (allowed) {
      const options = Object.fromEntries(Object.entries(allowed).filter(([id]) => !ids.includes(id)));
      if (!multi && v && !options[v]) options[v] = v;
      el = this.select({ '': 'Auswählen', ...options }, multi ? '' : v, (id) => {
        if (id || !multi) change(id);
      });
    } else {
      const ctrl = new EntityPicker({
        hass: this.hass,
        value: multi ? '' : v,
        domain: f.domains?.length ? f.domains : null,
        placeholder: 'Auswählen',
        onChange: change,
        filter: (id) => !ids.includes(id) && (!f.limit || f.limit.includes(id)),
      });
      this.controls.push(ctrl);
      el = ctrl.el;
    }
    return h(
      'div',
      { class: 'rt-stack' },
      ids.length
        ? h(
            'div',
            { class: 'user-chips' },
            ...ids.map((id) =>
              routineButton(
                allowed?.[id] || this.name(id),
                'close',
                () => {
                  set(ids.filter((x) => x !== id));
                  this.render(true);
                },
                'small',
              ),
            ),
          )
        : null,
      el,
    );
  }
  statesFor(entity) {
    const domain = entity?.split('.')[0];
    if (['person', 'device_tracker'].includes(domain)) return { home: 'Zu Hause', not_home: 'Abwesend' };
    if (domain === 'sun') return { above_horizon: 'Tag', below_horizon: 'Nacht' };
    return { on: 'Ein', off: 'Aus' };
  }
  actions(f, rows, set) {
    const condition = f.type === 'condition';
    return h(
      'div',
      { class: 'rt-stack' },
      ...rows.map((r, j) => {
        const targetDomains = r.action?.startsWith('cover_')
          ? ['cover']
          : ['scene', 'script'].includes(r.action)
            ? [r.action]
            : ['light', 'switch', 'fan', 'media_player'];
        const fields = condition
          ? [
              this.picker(
                {
                  type: 'entity',
                  domains: ['person', 'device_tracker', 'binary_sensor', 'input_boolean', 'switch', 'light', 'sun'],
                },
                r.entity,
                (x) => {
                  r.entity = x;
                  r.state = Object.keys(this.statesFor(x))[0];
                },
              ),
              this.select(this.statesFor(r.entity), r.state, (x) => (r.state = x)),
            ]
          : [
              f.key === 'bindings' && this.draft.inputs.trigger_entity?.startsWith('event.')
                ? this.select(routinePress, r.press_type || 'single_press', (x) => (r.press_type = x))
                : null,
              this.select(routineActions, r.action, (x) => {
                r.action = x;
                r.targets = [];
                this.render(true);
              }),
              this.picker(
                { multiple: true, type: 'entity', domains: targetDomains, limit: this.data.configured_target_ids },
                r.targets,
                (x) => (r.targets = x),
              ),
              r.action === 'turn_on'
                ? h('input', {
                    type: 'number',
                    min: 1,
                    max: 100,
                    placeholder: 'Helligkeit in %',
                    value: r.brightness_pct ?? '',
                    onInput: (e) => (r.brightness_pct = e.target.value ? Number(e.target.value) : null),
                  })
                : null,
            ];
        return h(
          'div',
          { class: 'rt-step' },
          h('div', { class: 'rt-stack' }, ...fields),
          h(
            'button',
            {
              class: 'icon-btn',
              'aria-label': 'Entfernen',
              onClick: () => {
                set(rows.filter((_, k) => k !== j));
                this.render(true);
              },
            },
            icon('mdi:close'),
          ),
        );
      }),
      routineButton(
        condition ? 'Bedingung hinzufügen' : 'Aktion hinzufügen',
        'plus',
        () => {
          set([...rows, condition ? { state: 'on' } : { action: 'toggle', targets: [] }]);
          this.render(true);
        },
        'small',
      ),
    );
  }
  field(f) {
    const { inputs, kind } = this.draft,
      v = inputs[f.key],
      set = (x) => (inputs[f.key] = x);
    const label = h('span', { class: 'field-label' }, f.label);
    let control;
    if (f.type === 'boolean')
      return h(
        'div',
        { class: 'rt-switch' },
        f.label,
        this.toggle(f.label, v, (x) => {
          set(x);
          this.render(true);
        }),
      );
    if (f.type === 'select' && f.multiple) {
      control = h(
        'div',
        { class: 'rt-days' },
        ...Object.entries(f.options).map(([id, name]) =>
          h(
            'button',
            {
              type: 'button',
              title: name,
              'aria-pressed': String(v.includes(id)),
              onClick: () => {
                set(v.includes(id) ? v.filter((x) => x !== id) : [...v, id]);
                this.render(true);
              },
            },
            name.slice(0, 2),
          ),
        ),
      );
    } else if (f.type === 'select')
      control = this.select(f.options, v, (x) => {
        set(x);
        this.render(true);
      });
    else if (['action', 'condition'].includes(f.type)) control = this.actions(f, v || [], set);
    else if (f.type === 'signal') {
      control = h(
        'div',
        { class: 'rt-stack' },
        this.select(
          { zha_event: 'ZHA', 'shelly.click': 'Shelly', mqtt: 'Zigbee2MQTT' },
          this.protocol || v?.kind || 'zha_event',
          (x) => {
            this.learning = null;
            this.protocol = x;
            set(null);
            this.render(true);
          },
        ),
        v
          ? h(
              'strong',
              {},
              [v.topic || this.name(v.data?.device_id), v.command || v.data?.command || v.data?.click_type].join(
                ' · ',
              ),
            )
          : null,
        routineButton(
          this.learning ? 'Taste drücken …' : v ? 'Erneut anlernen' : 'Anlernen starten',
          'remote',
          async () => {
            if (this.learning) return;
            const draft = this.draft;
            const attempt = {};
            this.learning = attempt;
            this.render(true);
            try {
              const res = await this.call('managed_automations/learn', {
                protocol: this.protocol || v?.kind || 'zha_event',
              });
              if (draft === this.draft && this.learning === attempt) set(res);
            } catch (e) {
              if (!this.dead && this.learning === attempt) this.error(e);
            } finally {
              if (this.learning === attempt) {
                this.learning = null;
                if (!this.dead) this.render(true);
              }
            }
          },
        ),
      );
    } else if (f.type === 'color') {
      const colors = {
        '': 'Unverändert',
        '#ffcb88': 'Warmweiß',
        '#ffffff': 'Weiß',
        '#ff8800': 'Orange',
        '#ff3333': 'Rot',
        '#22bb66': 'Grün',
        '#3377ff': 'Blau',
      };
      control = h(
        'div',
        { class: 'rt-colors' },
        ...Object.entries(colors).map(([color, title]) =>
          h(
            'button',
            {
              type: 'button',
              title,
              'aria-label': title,
              'aria-pressed': String(v === color),
              style: { '--swatch': color || 'transparent' },
              onClick: () => {
                set(color);
                this.render(true);
              },
            },
            color ? null : icon('mdi:close'),
          ),
        ),
        h(
          'label',
          {
            'aria-pressed': String(!!v && !colors[v]),
            style: {
              '--swatch': v && !colors[v] ? v : 'conic-gradient(#ff6565,#ffe58d,#6be1a6,#63a3ff,#e6a3ff,#ff6565)',
            },
          },
          h('input', {
            type: 'color',
            value: v || '#ffcb88',
            'aria-label': 'Andere Farbe',
            onChange: (e) => {
              set(e.target.value);
              this.render(true);
            },
          }),
        ),
      );
    } else if (['time', 'number'].includes(f.type)) {
      control = h(
        'div',
        { class: 'rt-input' },
        h('input', {
          type: f.type,
          'aria-label': f.label,
          min: f.min,
          max: f.max,
          step: f.step,
          value: v ?? '',
          placeholder: f.default == null ? 'Optional' : '',
          onInput: (e) =>
            set(e.target.value === '' ? null : f.type === 'number' ? Number(e.target.value) : e.target.value),
        }),
        f.unit || null,
      );
    } else {
      const limit =
        f.key === 'trigger_entity'
          ? this.data.configured_trigger_ids
          : ['target', 'entity'].includes(f.type) &&
              f.domains?.length &&
              f.domains.every((d) => ['light', 'switch', 'cover'].includes(d))
            ? this.data.configured_target_ids
            : null;
      control = this.picker({ ...f, limit }, v, set);
    }
    return h('div', { class: 'field rt-field' }, label, control);
  }
  simpleInput(field, values) {
    const key = field.key;
    const input = values['shelly_input_' + key.split('_')[0]];
    return input && !input.startsWith('event.') && /_(mode|custom_action)_(double|long)$/.test(key);
  }
  edit() {
    const d = this.draft,
      t = this.templates[d.kind],
      v = d.inputs;
    this.el.append(
      h(
        'div',
        { class: 'rt-bar' },
        routineButton(
          this.item ? 'Übersicht' : 'Auswahl',
          'chevron-left',
          () => this.go(this.item ? 'list' : 'catalog'),
          'rt-link',
        ),
        this.item && !t.native
          ? routineButton('Löschen', 'delete-outline', () => this.remove(), 'danger small')
          : null,
      ),
    );
    if (['modified', 'missing'].includes(this.item?.drift_status)) {
      this.el.append(routineButton('Gespeicherte Version wiederherstellen', 'restore', () => this.restore()));
    }
    if (!t.native)
      this.el.append(
        h(
          'label',
          { class: 'field' },
          h('span', { class: 'field-label' }, 'Name'),
          h('input', { type: 'text', value: d.name, onInput: (e) => (d.name = e.target.value) }),
        ),
      );
    else this.el.append(h('strong', {}, d.name));
    for (const section of new Set(t.fields.map((f) => f.section))) {
      if (
        d.kind === 'shelly' &&
        ((section === 'Eingang 1' && v.inputs === 'left') || (section === 'Eingang 0' && v.inputs === 'right'))
      )
        continue;
      const fields = t.fields.filter(
        (f) =>
          f.section === section &&
          !(d.kind === 'shelly' && this.simpleInput(f, v)) &&
          (!f.when || v[f.when[0]] === f.when[1]) &&
          (!f.unless || v[f.unless[0]] !== f.unless[1]),
      );
      if (!fields.length) continue;
      const open = this.opened.has(section);
      this.el.append(
        h(
          'section',
          { class: 'rt-section' },
          h(
            'button',
            {
              class: 'rt-heading',
              type: 'button',
              'aria-expanded': String(open),
              onClick: () => {
                if (open) this.opened.delete(section);
                else this.opened.add(section);
                this.render(true);
              },
            },
            section,
            icon(open ? 'mdi:chevron-up' : 'mdi:chevron-down'),
          ),
          open ? h('div', { class: 'rt-fields' }, ...fields.map((f) => this.field(f))) : null,
        ),
      );
    }
    const save = routineButton('Speichern', 'check', () => this.save(), 'primary');
    save.disabled = !!this.learning || !!this.busy;
    this.el.append(h('div', { class: 'rt-save' }, save));
  }
  async restore() {
    const item = this.item;
    const modified = item.drift_status === 'modified';
    if (
      !(await showConfirmDialog(this.el, {
        title: 'Automatisierung wiederherstellen?',
        message: modified ? 'Dadurch gehen die Änderungen in Home Assistant verloren.' : item.name,
        confirmLabel: 'Wiederherstellen',
      }))
    )
      return;
    try {
      const res = await this.call('managed_automations/reset', { record_id: item.id, force_overwrite: modified });
      if (!res.reset) throw Error('Bitte die Übersicht aktualisieren und erneut versuchen.');
      this.draft = null;
      this.page = 'list';
      await this.load();
    } catch (e) {
      this.error(e);
    }
  }
  async remove() {
    if (
      !(await showConfirmDialog(this.el, {
        title: 'Automatisierung löschen?',
        message: `„${this.item.name}“ aus Home Assistant entfernen?`,
        confirmLabel: 'Löschen',
      }))
    )
      return;
    try {
      const res = await this.call('managed_automations/delete', { record_id: this.item.id });
      if (!res.deleted) throw Error('Löschen fehlgeschlagen. Übersicht neu laden.');
      this.draft = null;
      this.page = 'list';
      await this.load();
    } catch (e) {
      this.error(e);
    }
  }
  async save() {
    if (this.busy || this.learning) return;
    const { kind, name, inputs } = this.draft;
    this.busy = true;
    const saveButton = this.el.querySelector('.rt-save button');
    if (saveButton) saveButton.disabled = true;
    try {
      if (!name.trim()) throw Error('Bitte einen Namen eingeben.');
      if (kind === 'native_blinds') {
        const blinds = await this.call('blinds/get');
        blinds[this.item.subject] = inputs;
        await this.call('blinds/save', { blinds });
      } else if (kind === 'native_adaptive') await this.call('adaptive_light/save', { config: inputs });
      else {
        const automation = { kind, name, inputs, id: this.item?.id, mode: this.item?.mode };
        let res = await this.call('managed_automations/save', { automation });
        if (res.requires_confirmation) {
          if (
            !(await showConfirmDialog(this.el, {
              title: 'Änderungen überschreiben?',
              message: 'Diese Automatisierung wurde in Home Assistant bearbeitet.',
              confirmLabel: 'Überschreiben',
            }))
          )
            return;
          res = await this.call('managed_automations/save', { automation, force_overwrite: true });
        }
        if (!res.saved) throw Error('Speichern fehlgeschlagen');
      }
      this.query = '';
      this.area = '';
      this.page = 'list';
      this.draft = null;
      await this.load();
      showToast(this.anchor || this.el, 'Gespeichert');
    } catch (e) {
      this.error(e);
    } finally {
      this.busy = false;
      if (saveButton?.isConnected) saveButton.disabled = false;
    }
  }
}

export class ManagedAutomationsModal {
  constructor(opts) {
    this.onClose = opts.onClose;
    const title = h('h2', {}, 'Automatisierungen');
    this.el = h('div', {
      class: 'overlay',
      onClick: (e) => {
        if (e.target === this.el) this.close();
      },
    });
    this.view = new ManagedAutomationsView({
      ...opts,
      toastAnchor: this.el,
      onHeaderChange: (text) => (title.textContent = text),
    });
    this.el.append(
      h(
        'div',
        { class: 'dialog ma-dialog', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Automatisierungen' },
        h(
          'div',
          { class: 'dialog-head' },
          h('div', { class: 'dialog-head-icon' }, icon('mdi:lightning-bolt-outline')),
          title,
          h(
            'button',
            { class: 'icon-btn', 'aria-label': 'Schließen', onClick: () => this.close() },
            icon('mdi:close'),
          ),
        ),
        h('div', { class: 'dialog-body' }, this.view.el),
      ),
    );
    this.key = (e) => {
      if (e.key === 'Escape') {
        if (this.view?.learning) {
          this.view.learning = null;
          this.view.render(true);
          return;
        }
        this.close();
      }
    };
    document.addEventListener('keydown', this.key);
  }
  close() {
    this.destroy();
    this.onClose?.();
  }
  destroy() {
    document.removeEventListener('keydown', this.key);
    this.view.destroy();
    this.el.remove();
  }
}
