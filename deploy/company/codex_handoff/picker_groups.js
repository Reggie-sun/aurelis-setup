// Local Codex preview. Only decorate the native model list. Model rows,
// entitlement checks, selection and sending remain owned by Codex.
(() => {
  if (location.protocol !== 'app:' || location.hostname !== '-' || window !== top) return;
  if (window.__aurelisPickerGroups) return;
  window.__aurelisPickerGroups = true;
  const listSelector = '[data-model-picker-view] [class^="ModelList-"]';
  const item = '[role="menuitemradio"]:not([data-aur-choice])';
  const isolated = window.__aurelisIsolatedPicker === true;
  const unavailable = !isolated && window.__aurelisCatalogUnavailable === true;
  const labels = {official: '官方订阅', aurelis: 'AURELIS'};
  const icons = {
    official: 'M12 2.5 20 6v5.6c0 4.1-2.8 7.2-8 9.9-5.2-2.7-8-5.8-8-9.9V6Z M8.4 11.8l2.5 2.5 4.9-5.2',
    aurelis: 'm3 20 8.1-16a1 1 0 0 1 1.8 0L21 20 M7 14.5h10 M10 20h4',
    back: 'M14 6l-6 6 6 6', next: 'M9 6l6 6-6 6', check: 'm5 12 4 4L19 6'
  };
  function icon(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    const path = document.createElementNS(svg.namespaceURI, 'path');
    path.setAttribute('d', icons[name]);
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('class', 'aur-' + name);
    svg.append(path);
    return svg;
  }
  const css = document.createElement('style');
  css.textContent = `
  [data-aur-layer] > :not([data-aur-nav]):not([data-aur-source]):not(.sr-only),
  [data-aur-layer="root"] > [data-aur-source],
  [data-aur-layer="official"] > [data-aur-source="aurelis"],
  [data-aur-layer="aurelis"] > [data-aur-source="official"],
  [data-aur-layer="root"] [data-aur-choice="root"],
  [data-aur-layer]:not([data-aur-layer="root"]) [data-aur-choice]:not([data-aur-choice="root"]) {
    display: none !important;
  }
  [data-aur-nav] { position: sticky; top: 0; z-index: 2; background: var(--color-background-surface, Canvas); color: inherit; }
  [data-aur-layer="root"] [data-aur-nav] { background: transparent; }
  [data-aur-choice] { display:flex; align-items:center; width:100%; gap:9px; height:38px;
    padding:0 10px; outline:none; border:none; border-radius:10px; background:transparent;
    cursor:pointer; color:inherit; font:inherit; font-size:14px; text-align:start; }
  [data-aur-choice]:hover, [data-aur-choice]:focus-visible { background:color-mix(in srgb,currentColor 7%,transparent); }
  [data-aur-choice] svg { width:17px;height:17px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linejoin:round;stroke-linecap:round; }
  [data-aur-choice] .aur-aurelis { color:light-dark(#5646dc,#b6aaff); stroke-width:2.3; }
  [data-aur-choice] .aur-next { opacity:.55; width:15px;height:15px; }
  [data-aur-choice] .aur-check { visibility:hidden; }
  [data-aur-current="official"] [data-aur-choice="official"] .aur-check,
  [data-aur-current="aurelis"] [data-aur-choice="aurelis"] .aur-check { visibility:visible; }
  [data-aur-choice] span { flex:1; font-weight:500; }
  [data-aur-choice="root"] { height:32px; font-size:13px; }
  [data-aur-layer="root"] [data-aur-notice] { display:none; }
  [data-aur-notice] { display:block; padding:0 10px 7px; font-size:12px; line-height:1.45; opacity:.74; text-wrap:pretty; }
  [data-aur-layer]:not([data-aur-layer="root"]) [data-aur-source] {scroll-margin-top:56px;}
  `;
  function button(id) {
    const b = document.createElement('button');
    b.type = 'button';
    b.setAttribute('role', 'menuitem');
    b.dataset.aurChoice = id;
    b.tabIndex = -1;
    const label = document.createElement('span');
    label.textContent = labels[id] || '';
    b.append(icon(id === 'root' ? 'back' : id), label);
    if (id !== 'root') b.append(icon('check'), icon('next'));
    return b;
  }
  function change(list, layer, keyboard) {
    const prev = list.dataset.aurLayer;
    const back = list.querySelector('[data-aur-choice="root"]');
    if (layer !== 'root') {
      back.querySelector('span').textContent = labels[layer];
      list.querySelector('[data-aur-notice]').textContent =
        isolated
          ? (layer === 'official'
            ? '当前窗口仅使用 AURELIS。请在官方 Codex 登录订阅账号，再从接入助手重新打开。'
            : '当前窗口使用 AURELIS 授权码。')
          : (layer === 'aurelis' && unavailable
            ? '暂无可用模型，请检查网络和授权后重新打开 Codex。'
            : (layer === 'aurelis'
              ? '切换后发送会把已完成的对话文字交给 AURELIS，并使用 AURELIS 余额。'
              : '切换后发送会把已完成的对话文字交给官方模型，并使用官方订阅额度。')
              + ' 新版切换后会关联本机记录。请用同一账号和授权从接入助手重开原对话。');
      back.setAttribute('aria-label', '返回渠道选择，' + labels[layer]);
    }
    list.dataset.aurLayer = layer;
    list.scrollTop = 0;
    const focus = layer === 'root'
      ? list.querySelector('[data-aur-choice="' + (prev === 'root' ? list.dataset.aurCurrent : prev) + '"]')
      : list.querySelector('[data-aur-source="' + layer + '"][aria-checked="true"]') ||
        list.querySelector('[data-aur-source="' + layer + '"]');
    if (keyboard && focus) {
      focus.focus({preventScroll:true});
      focus.scrollIntoView({block:'nearest'});
    }
  }
  function mount(list) {
    const rows = [...list.querySelectorAll(':scope > ' + item)];
    if (!rows.length || (!isolated && !unavailable && !rows.some(r => r.textContent.trim().startsWith('AURELIS · ')))) return;
    let current = isolated ? "aurelis" : null;
    for (const row of rows) {
      const source = isolated || row.textContent.trim().startsWith('AURELIS · ') ? 'aurelis' : 'official';
      if (row.dataset.aurSource !== source) row.dataset.aurSource = source;
      if (row.getAttribute('aria-checked') === 'true') current = source;
    }
    if (current) list.dataset.aurCurrent = current;
    else delete list.dataset.aurCurrent;
    const sync = nav => {
      for (const choice of nav.querySelectorAll('[data-aur-choice]:not([data-aur-choice="root"])')) {
        const checked = String(choice.dataset.aurChoice === current);
        if (choice.getAttribute('aria-current') !== checked) choice.setAttribute('aria-current', checked);
      }
    };
    const existing = list.querySelector(':scope > [data-aur-nav]');
    if (existing) return sync(existing);
    const nav = document.createElement('div');
    nav.dataset.aurNav = '';
    const note = document.createElement('span');
    note.dataset.aurNotice = '';
    nav.append(button('official'),button('aurelis'),button('root'),note);
    sync(nav);
    nav.addEventListener('click', event => {
      const target = event.target.closest('[data-aur-choice]');
      if (!target) return;
      event.preventDefault();
      event.stopPropagation();
      change(list, target.dataset.aurChoice, event.detail === 0);
    });
    list.prepend(nav);
    list.dataset.aurLayer = 'root';
    list.scrollTop = 0;
    const menu = list.closest('[role="menu"]');
    menu.addEventListener('keydown', event => {
      if (list.closest('[data-model-picker-view]')?.dataset.modelPickerView !== 'advanced') return;
      const root = list.dataset.aurLayer === 'root';
      const key = event.key;
      const entries = [...list.querySelectorAll('[data-aur-choice], [data-aur-source]')].filter(e => e.offsetHeight);
      const pos = entries.indexOf(document.activeElement);
      if (!entries.length) return;
      const step = key === 'ArrowDown' ? 1 : key === 'ArrowUp' ? -1 : 0;
      let run;
      if (step || key === 'Home' || key === 'End') {
        const i = key === 'Home' ? 0 : key === 'End' ? entries.length - 1 :
          pos === -1 ? (step > 0 ? 0 : entries.length - 1) : (pos + step + entries.length) % entries.length;
        run = () => { entries[i].focus({preventScroll:true}); entries[i].scrollIntoView({block:'nearest'}); };
      } else if (!root && ['Escape','ArrowLeft'].includes(key)) {
        run = () => change(list, 'root', true);
      } else if (pos >= 0 && entries[pos].hasAttribute('data-aur-choice') &&
          ['Enter',' ','ArrowRight'].includes(key)) {
        run = () => entries[pos].click();
      } else if (root && ['Enter',' '].includes(key)) {
        run = () => entries[0].focus();
      } else return;
      event.preventDefault();
      event.stopImmediatePropagation();
      run();
    }, true);
  }
  // Radix closes on document capture. Handle Back at the previous phase,
  // and leave Escape on the root and all unrelated menus to the native app.
  window.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const list = event.target.closest?.('[role="menu"]')?.querySelector(
      '[data-model-picker-view="advanced"] [data-aur-layer]:not([data-aur-layer="root"])'
    );
    if (!list || !list.offsetHeight) return;
    event.stopImmediatePropagation();
    event.preventDefault();
    change(list, 'root', true);
  }, true);
  function update() {
    const lists = document.querySelectorAll(listSelector);
    if (!lists.length) return;
    if (!css.isConnected) document.head.append(css);
    for (const list of lists) mount(list);
  }
  const observer = new MutationObserver(changes => {
    let refresh = false;
    for (const c of changes) {
      if (c.type === 'attributes' || c.target.closest?.('[data-model-picker-view]')) refresh = true;
      else if (!refresh) refresh = [...c.addedNodes].some(n => n.nodeType === 1 &&
          (n.matches('[data-model-picker-view]') || n.querySelector('[data-model-picker-view]')));
      if (c.type === 'attributes' && c.attributeName === 'data-model-picker-view' &&
          c.target.dataset.modelPickerView !== 'advanced') {
        const list = c.target.querySelector('[data-aur-layer]');
        if (list) change(list,'root',false);
      }
    }
    if (refresh) update();
  });
  observer.observe(document, {subtree:true, childList:true, attributes:true,
    attributeFilter:['aria-checked','data-model-picker-view']});
  update();
})();
