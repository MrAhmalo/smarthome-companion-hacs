import { h, icon, COLORS, COLOR_NAMES, COLOR_LABELS_DE, resolveColor, positionFloatingMenu } from '../lib/util.js';

export class ColorPicker {
  /**
   * @param {{
   *   value: string,
   *   onChange: (colorName: string) => void,
   *   label?: string,
   *   allowAuto?: boolean,
   * }} opts
   */
  constructor({ value = '', onChange, label = 'Farbe', allowAuto = true }) {
    this.value = value || '';
    this.onChange = onChange;
    this.label = label;
    this.allowAuto = allowAuto;
    this.isOpen = false;

    this._onDocClick = (e) => {
      const path = e.composedPath?.() || [];
      if (!path.includes(this.el) && !path.includes(this.dropdown)) this._close();
    };

    this._build();
  }

  _build() {
    this.swatchDot = h('span', { class: 'cp-dot' });
    this.labelEl = h('span', { class: 'cp-label' });
    this.chevron = icon('mdi:chevron-down', 'cp-chevron');

    this.box = h('button', {
      type: 'button',
      class: 'cp-box',
      role: 'combobox',
      'aria-expanded': 'false',
      onClick: (e) => { e.stopPropagation(); this._toggle(); },
      onKeydown: (e) => {
        if (e.key === 'Escape') { e.stopPropagation(); this._close(); }
        else if (e.key === 'ArrowDown') {
          e.preventDefault();
          if (!this.isOpen) this._open();
          this.optionsList.querySelector('.cp-item')?.focus();
        }
      },
    }, this.swatchDot, this.labelEl, this.chevron);

    this.optionsList = h('div', { class: 'cp-list', role: 'listbox' });
    this.dropdown = h('div', { class: 'cp-dropdown', hidden: true }, this.optionsList);

    this.el = h('div', { class: 'color-picker' }, this.box, this.dropdown);
    this._updateBox();
  }

  _setValue(val) {
    this.value = val;
    this._updateBox();
    this.onChange?.(val);
    this._close();
  }

  _updateBox() {
    const hex = resolveColor(this.value);
    const label = COLOR_LABELS_DE[this.value] || this.value || 'Automatisch';
    this.labelEl.textContent = label;
    if (hex) {
      this.swatchDot.style.background = hex;
      this.swatchDot.style.boxShadow = `0 0 8px ${hex}88`;
    } else {
      this.swatchDot.style.background = 'var(--cd-accent)';
      this.swatchDot.style.boxShadow = 'none';
    }
  }

  _toggle() {
    if (this.isOpen) this._close();
    else this._open();
  }

  _open() {
    if (this.isOpen) return;
    this.isOpen = true;
    this.dropdown.hidden = false;
    this.box.dataset.open = '';
    this.box.setAttribute('aria-expanded', 'true');
    this._renderOptions();
    this._portalCleanup?.();
    this._portalCleanup = positionFloatingMenu(this.box, this.dropdown, {
      minWidth: 250,
      maxHeight: 260,
      matchWidth: false,
      alignRight: true,
    });
    if (this._docTimer) {
      clearTimeout(this._docTimer);
      this._docTimer = null;
    }
    this._docTimer = setTimeout(() => {
      this._docTimer = null;
      if (!this.isOpen) return;
      document.addEventListener('pointerdown', this._onDocClick);
    }, 20);
  }

  _close() {
    if (this._docTimer) {
      clearTimeout(this._docTimer);
      this._docTimer = null;
    }
    if (!this.isOpen) return;
    this.isOpen = false;
    this._portalCleanup?.();
    this._portalCleanup = null;
    this.dropdown.hidden = true;
    delete this.box.dataset.open;
    this.box.setAttribute('aria-expanded', 'false');
    document.removeEventListener('pointerdown', this._onDocClick);
  }

  destroy() {
    this._close();
    if (this._docTimer) {
      clearTimeout(this._docTimer);
      this._docTimer = null;
    }
    this._portalCleanup?.();
    this._portalCleanup = null;
    document.removeEventListener('pointerdown', this._onDocClick);
  }

  _renderOptions() {
    const list = [];
    if (this.allowAuto) {
      list.push(['', 'Automatisch', 'var(--cd-accent)']);
    }
    for (const name of COLOR_NAMES) {
      list.push([name, COLOR_LABELS_DE[name] || name, COLORS[name]]);
    }

    const items = list.map(([val, label, hex]) => {
      const isSel = (this.value || '') === val;
      const dot = h('span', { class: 'cp-dot', style: { background: hex } });
      const name = h('span', { class: 'cp-opt-name', title: label }, label);
      const chk = isSel ? icon('mdi:check', 'cp-check') : null;
      return h('div', {
        class: 'cp-item', ...(isSel ? { 'data-active': '' } : {}),
        role: 'option',
        tabindex: '0',
        'aria-selected': String(isSel),
        onClick: (e) => { e.stopPropagation(); this._setValue(val); },
        onKeydown: (e) => {
          if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); e.stopPropagation(); this._setValue(val); }
          else if (e.key === 'Escape') { e.stopPropagation(); this._close(); this.box.focus(); }
          else if (e.key === 'ArrowDown' && e.currentTarget.nextElementSibling) { e.preventDefault(); e.currentTarget.nextElementSibling.focus(); }
          else if (e.key === 'ArrowUp' && e.currentTarget.previousElementSibling) { e.preventDefault(); e.currentTarget.previousElementSibling.focus(); }
        },
      }, dot, name, chk);
    });
    this.optionsList.replaceChildren(...items);
  }
}
