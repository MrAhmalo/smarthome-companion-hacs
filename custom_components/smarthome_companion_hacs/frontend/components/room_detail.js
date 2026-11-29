// Room detail subview: dedicated granular control page for a single room.
import {
  h, icon, isActive, domainOf, evaluatePowerLockClient,
} from '../lib/util.js';
import { Tile, GroupTile } from './tile.js';
import { effectiveCategory, applySmartTileLayout, GROUPS, average } from './room.js';
import { createCoverRow, updateCoverRow } from './cover_row.js';

export class RoomDetailView {
  constructor(roomSpec, ctx, onBack) {
    this.spec = roomSpec;
    this.ctx = { ...(ctx || {}), isDetail: true };
    this.onBack = onBack;
    this.hass = null;

    const tiles = roomSpec.tiles || [];
    // Partition by effective category (custom category takes priority!)
    this.smokeSpecs = tiles.filter((t) => effectiveCategory(t) === 'rauchmelder');
    this.coverSpecs = tiles.filter((t) => effectiveCategory(t) === 'cover');
    this.lightSpecs = tiles.filter((t) => effectiveCategory(t) === 'light');
    this.switchSpecs = tiles.filter((t) => ['switch', 'outlet', 'valve', 'pumpe'].includes(effectiveCategory(t)));
    this.mediaSpecs = tiles.filter((t) => effectiveCategory(t) === 'media_player');
    this.otherSpecs = tiles.filter((t) =>
      !['rauchmelder', 'cover', 'light', 'switch', 'outlet', 'valve', 'pumpe', 'media_player'].includes(effectiveCategory(t)));

    const makeTileInstance = (t) => {
      if (t.is_group) return new GroupTile(t, this.ctx);
      return new Tile(t, this.ctx);
    };

    // Strict priority for non-cover devices: 0. Rauchmelder, 1. Media, 2. Light, 3. Switches, 4. Other
    const otherDeviceSpecs = [
      ...this.smokeSpecs,
      ...this.mediaSpecs,
      ...this.lightSpecs,
      ...this.switchSpecs,
      ...this.otherSpecs,
    ];
    this.childTiles = otherDeviceSpecs.map(makeTileInstance);

    this._build();
  }

  _build() {
    const { spec } = this;

    // ── Header Left ──
    const titleWrap = h('div', { class: 'room-detail-title-wrap' },
      h('div', { class: 'icon' }, icon(spec.icon || 'mdi:home')),
      h('h2', { class: 'room-detail-title' }, spec.name));

    this.metaEl = h('div', { class: 'room-detail-meta' });

    // ── Header Right: Group Quick Action Controls (Identical to Room cards: Icon + active count badge) ──
    this.groups = GROUPS
      .map((g) => {
        let matchingTiles = [];
        if (g.key === 'light') matchingTiles = this.lightSpecs;
        else if (g.key === 'cover') matchingTiles = this.coverSpecs;
        else if (g.key === 'switch') matchingTiles = this.switchSpecs;
        const ids = [];
        const seen = new Set();
        for (const t of matchingTiles) {
          const eids = t.is_group && Array.isArray(t.entity_ids)
            ? t.entity_ids
            : (t.entity_id ? [t.entity_id] : []);
          for (const eid of eids) {
            if (eid && !seen.has(eid)) {
              seen.add(eid);
              ids.push(eid);
            }
          }
        }
        return {
          ...g,
          ids,
        };
      })
      .filter((g) => g.ids.length > 0)
      .map((g) => {
        const btn = h('button', {
          class: 'ctrl-btn', type: 'button', 'aria-label': g.label, title: g.label,
          style: { '--group-color': g.color },
          onClick: (e) => { e.stopPropagation(); this._toggleGroup(g); },
        }, icon(g.icon));
        return { ...g, btn };
      });

    this.actionsEl = h('div', { class: 'room-detail-actions' }, ...this.groups.map((g) => g.btn));

    const head = h('div', { class: 'room-detail-head' },
      h('div', { class: 'room-detail-left' }, titleWrap, this.metaEl),
      this.actionsEl);

    // ── Body: Unified Device Container ──
    const bodyChildren = [];

    // 1. Cover rows (granular position sliders & controls)
    if (this.coverSpecs.length > 0) {
      this.coverRows = this.coverSpecs.map((cSpec) => this._buildCoverRow(cSpec));
      const coverList = h('div', { class: 'cover-detail-list' }, ...this.coverRows.map((cr) => cr.row));
      bodyChildren.push(coverList);
    }

    // 2. All other tiles in responsive smart grid (Media, Lights, Switches, Others)
    if (this.childTiles.length > 0) {
      this.gridEl = h('div', { class: 'tile-grid' }, this.childTiles.map((t) => t.el));
      bodyChildren.push(this.gridEl);
      this._orderAndLayoutTiles();
    }

    const bodyCard = h('div', { class: 'card room-detail-body' }, ...bodyChildren);

    this.el = h('div', { class: 'room-detail-page' }, head, bodyCard);
  }

  _toggleGroup(group) {
    if (!this.hass) return;
    const states = group.ids.map((id) => this.hass.states[id]).filter(Boolean);
    if (group.key === 'cover') {
      const anyOpen = states.some((s) => s.state !== 'closed');
      const targetService = anyOpen ? 'close_cover' : 'open_cover';
      const coverIds = [];
      const otherIds = [];
      for (const id of group.ids) {
        if (domainOf(id) === 'cover') coverIds.push(id);
        else otherIds.push(id);
      }
      if (coverIds.length) {
        this.hass.callService('cover', targetService, { entity_id: coverIds });
      }
      if (otherIds.length) {
        this.hass.callService('homeassistant', targetService === 'close_cover' ? 'turn_off' : 'turn_on', { entity_id: otherIds });
      }
    } else {
      const anyOn = states.some((s) => isActive(s));
      const targetService = anyOn ? 'turn_off' : 'turn_on';
      const targetIds = targetService === 'turn_off'
        ? group.ids.filter((id) => {
          const tileSpec = (this.spec.tiles || []).find((t) => t.entity_id === id)
            || (this.spec.tiles || []).flatMap((t) => t.children || []).find((c) => c.entity_id === id);
          return !evaluatePowerLockClient(this.hass, tileSpec).blocked;
        })
        : group.ids;
      if (!targetIds.length) return;
      const byDomain = {};
      for (const id of targetIds) {
        const dom = domainOf(id);
        (byDomain[dom] ||= []).push(id);
      }
      for (const [dom, ids] of Object.entries(byDomain)) {
        if (['light', 'switch', 'input_boolean'].includes(dom)) {
          this.hass.callService(dom, targetService, { entity_id: ids });
        } else if (dom === 'valve') {
          this.hass.callService('valve', targetService === 'turn_on' ? 'open_valve' : 'close_valve', { entity_id: ids });
        } else {
          this.hass.callService('homeassistant', targetService, { entity_id: ids });
        }
      }
    }
  }

  _buildCoverRow(spec) {
    return createCoverRow(spec, { getHass: () => this.hass, ctx: this.ctx });
  }

  update(hass) {
    this.hass = hass;

    // Group quick controls (clean icons only, no clipped numbers)
    if (this.groups) {
      for (const g of this.groups) {
        const states = g.ids.map((id) => hass.states[id]).filter(Boolean);
        const count = g.key === 'cover'
          ? states.filter((s) => s.state !== 'closed').length
          : states.filter((s) => isActive(s)).length;
        g.btn.toggleAttribute('data-on', count > 0);
      }
    }

    // Update child tiles
    this.childTiles.forEach((t) => t.update(hass));
    if (this.childTiles.length > 0) {
      this._orderAndLayoutTiles();
    }

    // Update covers with granular positions
    if (this.coverRows) {
      for (const cr of this.coverRows) {
        updateCoverRow(cr, hass);
      }
    }

    // Header sensor chips (interactive buttons matching Room status bar, unified n. V. handling)
    const { sensors } = this.spec;
    const temp = sensors.temperature?.length ? average(hass, sensors.temperature) : null;
    const hum = sensors.humidity?.length ? average(hass, sensors.humidity) : null;
    const tempUnav = (sensors.temperature?.length || 0) > 0 && !temp;
    const humUnav = (sensors.humidity?.length || 0) > 0 && !hum;
    const mot = (sensors.motion || []).some((id) => hass.states[id]?.state === 'on');
    const moi = (sensors.moisture || []).some((id) => ['on', 'wet', 'detected', 'true'].includes(String(hass.states[id]?.state || '').toLowerCase()));
    const tileSmokeIds = this.smokeSpecs.map((t) => t.entity_id).filter(Boolean);
    const allSmokeIds = Array.from(new Set([...(sensors.smoke || []), ...tileSmokeIds]));
    const smokeTriggered = allSmokeIds.some((id) => {
      const v = String(hass.states[id]?.state || '').toLowerCase();
      return ['on', 'detected', 'smoke', 'alarm', 'true'].includes(v);
    });
    const smokeAllUnav = allSmokeIds.length > 0 && allSmokeIds.every((id) => isUnavailable(hass.states[id]));
    this.el.toggleAttribute('data-smoke-alarm', smokeTriggered);
    const chipKey = `${temp || (tempUnav ? 'nv' : '')}|${hum || (humUnav ? 'nv' : '')}|${mot ? 1 : 0}|${moi ? 1 : 0}|${allSmokeIds.length}|${smokeTriggered ? 1 : 0}|${smokeAllUnav ? 1 : 0}`;
    if (chipKey !== this._chipKey) {
      this._chipKey = chipKey;
      const mkChip = (eid, attrs, ...children) => h('button', {
        type: 'button',
        class: 'room-detail-chip',
        ...attrs,
        onClick: (e) => {
          e.stopPropagation();
          if (eid) moreInfo(e.currentTarget, eid);
        },
      }, ...children);
      const chips = [];
      if (allSmokeIds.length > 0) {
        if (smokeTriggered) {
          chips.push(mkChip(allSmokeIds[0], { style: { color: '#fff', background: '#dc2626', fontWeight: '700' } }, icon('mdi:smoke-detector-alert'), 'Rauch!'));
        } else if (smokeAllUnav) {
          chips.push(mkChip(allSmokeIds[0], { 'data-unavail': '', title: 'Rauchmelder n. V.' }, icon('mdi:smoke-detector'), 'n. V.'));
        } else {
          chips.push(mkChip(allSmokeIds[0], { title: 'Rauchmelder OK' }, icon('mdi:smoke-detector'), 'OK'));
        }
      }
      if (temp || tempUnav) chips.push(mkChip(sensors.temperature?.[0], tempUnav ? { 'data-unavail': '' } : {}, icon('mdi:thermometer'), temp || 'n. V.'));
      if (hum || humUnav) chips.push(mkChip(sensors.humidity?.[0], humUnav ? { 'data-unavail': '' } : {}, icon('mdi:water-percent'), hum || 'n. V.'));
      if (mot) chips.push(mkChip(sensors.motion?.[0], { style: { color: '#fb8c00' } }, icon('mdi:motion-sensor'), 'Bewegung'));
      if (moi) chips.push(mkChip(sensors.moisture?.[0], { style: { color: '#ef4444' } }, icon('mdi:water-alert'), 'Feuchtigkeit'));
      this.metaEl.replaceChildren(...chips);
    }
  }

  _orderAndLayoutTiles() {
    if (!this.gridEl || !this.childTiles.length) return;
    applySmartTileLayout(this.childTiles, this.gridEl);
  }
}
