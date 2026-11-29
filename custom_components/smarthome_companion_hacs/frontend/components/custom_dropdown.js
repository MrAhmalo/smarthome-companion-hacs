// CustomDropdown: bespoke select component replacing native browser <select>.
import { h, icon, positionFloatingMenu } from '../lib/util.js';

export class CustomDropdown {
  /**
   * @param {{
   *   options: Array<{value: string, label: string, icon?: string, color?: string, sub?: string}>,
   *   value: string,
   *   placeholder?: string,
   *   disabled?: boolean,
   *   searchable?: boolean,
   *   onChange: (val: string) => void
   * }} opts
   */
  constructor({ options, items, value, placeholder = 'Auswählen', disabled = false, searchable, onChange }) {
    const raw = options || items || [];
    this.options = raw.map((o) => ({
      ...o,
      value: String(o.value !== undefined ? o.value : (o.id !== undefined ? o.id : '')),
      label: String(o.label || o.name || ''),
    }));
    this.value = String(value !== undefined && value !== null ? value : '');
    this.placeholder = placeholder;
    this.disabled = disabled;
    this.searchable = searchable !== undefined ? searchable : this.options.length > 5;
    this.onChange = onChange;
    this.isOpen = false;
    this.searchQuery = '';
    this._portalCleanup = null;

    this._onDocClick = (e) => {
      if (!this.isOpen) return;
      const path = e.composedPath?.() || [];
      if (!path.includes(this.el) && !path.includes(this.menu)) {
        this.close();
      }
    };

    this._build();
  }

  destroy() {
    this.close();
    this._portalCleanup?.();
    this._portalCleanup = null;
    document.removeEventListener('pointerdown', this._onDocClick);
  }

  setDisabled(disabled) {
    this.disabled = !!disabled;
    this.box.classList.toggle('disabled', this.disabled);
    if (this.disabled) this.close();
  }

  setValue(val) {
    this.value = String(val !== undefined && val !== null ? val : '');
    this._updateSelected();
  }

  setOptions(opts) {
    const raw = opts || [];
    this.options = raw.map((o) => ({
      ...o,
      value: String(o.value !== undefined ? o.value : (o.id !== undefined ? o.id : '')),
      label: String(o.label || o.name || ''),
    }));
    this.searchable = this.options.length > 5;
    if (this.searchRow) this.searchRow.hidden = !this.searchable;
    this._updateSelected();
    if (this.isOpen) this._renderList();
  }

  _build() {
    this.iconEl = h('div', { class: 'cdd-icon', hidden: true });
    this.textEl = h('div', { class: 'cdd-text' }, this.placeholder);
    this.chevron = icon('mdi:chevron-down', 'cdd-chevron');

    this.box = h('div', {
      class: `cdd-box${this.disabled ? ' disabled' : ''}`,
      role: 'combobox',
      tabindex: this.disabled ? '-1' : '0',
      'aria-expanded': 'false',
      onClick: (e) => {
        e.stopPropagation();
        if (this.disabled) return;
        this.toggle();
      },
      onKeydown: (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          this.toggle();
        } else if (e.key === 'Escape') {
          this.close();
        } else if (e.key === 'ArrowDown') {
          e.preventDefault();
          if (!this.isOpen) this.open();
          this.listContainer?.querySelector('.cdd-item')?.focus();
        }
      },
    }, this.iconEl, this.textEl, this.chevron);

    this.searchInput = h('input', {
      type: 'text',
      class: 'cdd-search-input',
      placeholder: 'Suchen',
      autocomplete: 'off',
      spellcheck: 'false',
      onClick: (e) => e.stopPropagation(),
      onInput: (e) => {
        this.searchQuery = e.target.value;
        this._renderList();
      },
      onKeydown: (e) => {
        if (e.key === 'Escape') {
          e.stopPropagation();
          this.close();
          this.box.focus();
        } else if (e.key === 'ArrowDown') {
          e.preventDefault();
          this.listContainer?.querySelector('.cdd-item')?.focus();
        } else if (e.key === 'Enter') {
          e.preventDefault();
          this.listContainer?.querySelector('.cdd-item')?.click();
        }
      },
    });
    this.searchRow = h('div', { class: 'cdd-search-row', hidden: !this.searchable }, icon('mdi:magnify'), this.searchInput);
    this.listContainer = h('div', { class: 'cdd-list' });
    this.menu = h('div', { class: 'cdd-menu', hidden: true }, this.searchRow, this.listContainer);

    this.el = h('div', { class: 'custom-dropdown' }, this.box, this.menu);
    this._updateSelected();
  }

  _updateSelected() {
    const sel = this.options.find((o) => o.value === this.value);
    if (sel) {
      this.textEl.textContent = sel.label;
      this.textEl.classList.remove('placeholder');
      if (sel.icon) {
        this.iconEl.replaceChildren(icon(sel.icon));
        if (sel.color) this.iconEl.style.color = sel.color;
        else this.iconEl.style.color = '';
        this.iconEl.hidden = false;
      } else if (sel.color) {
        const dot = h('span', { class: 'cdd-dot', style: { background: sel.color } });
        this.iconEl.replaceChildren(dot);
        this.iconEl.hidden = false;
      } else {
        this.iconEl.hidden = true;
      }
    } else {
      this.textEl.textContent = this.placeholder;
      this.textEl.classList.add('placeholder');
      this.iconEl.hidden = true;
    }
  }

  toggle() {
    if (this.isOpen) this.close();
    else this.open();
  }

  open() {
    if (this.disabled || this.isOpen) return;
    this.isOpen = true;
    this.box.dataset.open = '';
    this.box.setAttribute('aria-expanded', 'true');
    this.menu.hidden = false;
    this.searchQuery = '';
    if (this.searchInput) this.searchInput.value = '';
    if (this.searchRow) this.searchRow.hidden = !this.searchable;
    this._renderList();
    this._portalCleanup?.();
    this._portalCleanup = positionFloatingMenu(this.box, this.menu, {
      maxHeight: 280,
      matchWidth: true,
    });
    document.addEventListener('pointerdown', this._onDocClick);

    if (this.searchable && this.searchInput && window.matchMedia?.('(pointer: fine)').matches) {
      setTimeout(() => this.searchInput.focus(), 20);
    }
  }

  close() {
    if (!this.isOpen) return;
    this.isOpen = false;
    this._portalCleanup?.();
    this._portalCleanup = null;
    delete this.box.dataset.open;
    this.box.setAttribute('aria-expanded', 'false');
    this.menu.hidden = true;
    document.removeEventListener('pointerdown', this._onDocClick);
  }

  _renderMenu() {
    this._renderList();
  }

  _renderList() {
    const q = this.searchQuery.toLowerCase().trim();
    const filtered = q
      ? this.options.filter((o) => o.label.toLowerCase().includes(q) || (o.sub && o.sub.toLowerCase().includes(q)))
      : this.options;

    if (!filtered.length) {
      this.listContainer.replaceChildren(h('div', { class: 'cdd-empty' }, 'Kein Treffer'));
      return;
    }

    const listNodes = filtered.map((opt) => {
      const isSelected = opt.value === this.value;
      const iconWrap = h('div', { class: 'cdd-item-icon' });
      if (opt.icon) {
        iconWrap.append(icon(opt.icon));
        if (opt.color) iconWrap.style.color = opt.color;
      } else if (opt.color) {
        iconWrap.append(h('span', { class: 'cdd-dot', style: { background: opt.color } }));
      } else {
        iconWrap.style.display = 'none';
      }

      const labelWrap = h('div', { class: 'cdd-item-texts' },
        h('div', { class: 'cdd-item-label' }, opt.label),
        opt.sub ? h('div', { class: 'cdd-item-sub' }, opt.sub) : null);

      const checkWrap = h('div', { class: 'cdd-item-check' });
      if (isSelected) checkWrap.append(icon('mdi:check'));

      return h('div', {
        class: `cdd-item${isSelected ? ' selected' : ''}`,
        role: 'option',
        tabindex: '0',
        'aria-selected': String(isSelected),
        onClick: (e) => {
          e.stopPropagation();
          this.value = opt.value;
          this._updateSelected();
          this.close();
          this.onChange?.(opt.value);
        },
        onKeydown: (e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            e.stopPropagation();
            this.value = opt.value;
            this._updateSelected();
            this.close();
            this.onChange?.(opt.value);
          } else if (e.key === 'Escape') {
            e.stopPropagation();
            this.close();
            this.box.focus();
          } else if (e.key === 'ArrowDown' && e.currentTarget.nextElementSibling) {
            e.preventDefault();
            e.currentTarget.nextElementSibling.focus();
          } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            if (e.currentTarget.previousElementSibling) e.currentTarget.previousElementSibling.focus();
            else if (this.searchable) this.searchInput.focus();
          }
        },
      }, iconWrap, labelWrap, checkWrap);
    });

    this.listContainer.replaceChildren(...listNodes);
  }
}

