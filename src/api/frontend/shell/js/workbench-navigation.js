(function () {
  'use strict';

  const primary = document.getElementById('wbPrimary');
  const discovery = document.getElementById('wbDiscoverItems');
  const discover = document.getElementById('wbDiscover');
  const trigger = document.getElementById('wbDiscoverButton');
  const panel = document.getElementById('wbDiscoverPanel');
  const customize = document.getElementById('wbCustomize');
  const settings = document.getElementById('wbProjectSettings');
  const loop = document.getElementById('wbLoopHeader');
  const defaults = [primary, discovery].map(group => Array.from(group.children, link => link.id));
  const links = new Map(defaults.flat().map(id => [id, document.getElementById(id)]));
  const storageKey = 'grape.workbench.menu.v1';
  // B2 待定数值：唯一来源 = 服务端注入的 window.__FEATURES__.ui（src/api/frontend_flags.py）；
  // 未配置时为 <undecided: ...> 占位，指针离开即关闭，不写入默认延迟，
  // 登记见 docs/10-design/grape-context/pending-values.md。
  const UI_HOVER_CLOSE_DELAY_MS = (function () {
    const ui = window.__FEATURES__ && window.__FEATURES__.ui;
    const v = ui ? ui.hover_close_delay_ms : null;
    return typeof v === 'number' && isFinite(v) ? v : null;
  })();
  let dialog;
  let menuOverlay;
  let discoveryPinned = false;
  let discoveryCloseTimer = null;

  function menuText(key) {
    const full = 'app.workbench_menu.' + key;
    return window.I18N ? window.I18N.t(full) || full : full;
  }

  function button(label, action) {
    const element = document.createElement('button');
    element.type = 'button';
    element.textContent = label;
    element.addEventListener('click', action);
    return element;
  }

  function cancelDiscoveryClose() {
    if (discoveryCloseTimer === null) return;
    clearTimeout(discoveryCloseTimer);
    discoveryCloseTimer = null;
  }

  function setDiscovery(open) {
    cancelDiscoveryClose();
    panel.hidden = !open;
    trigger.setAttribute('aria-expanded', String(open));
    if (!open) discoveryPinned = false;
  }

  function readLayout() {
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey));
      if (Array.isArray(saved) && saved.length === 2 && saved.every(Array.isArray)) {
        const ids = saved.flat();
        if (ids.length === links.size && new Set(ids).size === links.size &&
            ids.every(id => links.has(id))) return saved;
      }
    } catch (_) {}
    return defaults.map(group => group.slice());
  }

  function applyLayout(layout) {
    [primary, discovery].forEach((group, index) => {
      group.append(...layout[index].map(id => links.get(id)));
    });
    window.workbenchNavigation.sync(window._currentView);
  }

  function move(layout, id, targetGroup, beforeId) {
    if (id === beforeId || !links.has(id)) return;
    const source = layout.find(group => group.includes(id));
    source.splice(source.indexOf(id), 1);
    const target = layout[targetGroup];
    const index = target.indexOf(beforeId);
    target.splice(index < 0 ? target.length : index, 0, id);
  }

  function closeEditor() {
    if (!dialog) return;
    menuOverlay.remove();
    dialog = null;
    menuOverlay = null;
    trigger.focus();
  }

  function openEditor() {
    let draft = readLayout();
    // 普通遮罩而非原生模态 top layer，外部检查器的高亮层才能盖在弹层之上。
    dialog = document.createElement('div');
    dialog.className = 'wb-menu-dialog';
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-labelledby', 'wbMenuTitle');
    dialog.tabIndex = -1;
    const header = document.createElement('header');
    header.className = 'wb-menu-head';
    const title = document.createElement('h2');
    title.id = 'wbMenuTitle';
    title.textContent = menuText('title');
    const close = button('✕', closeEditor);
    close.className = 'wb-menu-close';
    close.setAttribute('aria-label', menuText('close'));
    header.append(title, close);
    const body = document.createElement('div');
    body.className = 'wb-menu-body';
    const actions = document.createElement('footer');

    function render(focusId, actionIndex) {
      body.replaceChildren();
      draft.forEach((ids, groupIndex) => {
        const group = document.createElement('section');
        const heading = document.createElement('h3');
        heading.textContent = menuText(groupIndex ? 'discover' : 'primary');
        group.append(heading);
        group.addEventListener('dragover', event => event.preventDefault());
        group.addEventListener('drop', event => {
          event.preventDefault();
          move(draft, event.dataTransfer.getData('text/plain'), groupIndex,
            event.target.closest('[data-menu-id]')?.dataset.menuId);
          render();
        });
        ids.forEach((id, index) => {
          const row = document.createElement('div');
          row.className = 'wb-menu-row';
          row.dataset.menuId = id;
          row.draggable = true;
          row.addEventListener('dragstart', event => event.dataTransfer.setData('text/plain', id));
          const link = links.get(id);
          const icon = link.querySelector('.wb-icon').cloneNode(true);
          const name = link.querySelector('.wb-label').cloneNode(true);
          const grip = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
          grip.setAttribute('class', 'wb-menu-grip');
          grip.setAttribute('viewBox', '0 0 24 24');
          grip.setAttribute('aria-hidden', 'true');
          [[9, 5], [15, 5], [9, 12], [15, 12], [9, 19], [15, 19]].forEach(([cx, cy]) => {
            const dot = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
            dot.setAttribute('cx', cx);
            dot.setAttribute('cy', cy);
            dot.setAttribute('r', 1.6);
            grip.append(dot);
          });
          const tools = [
            button('↑', () => {
              move(draft, id, groupIndex, ids[index - 1]);
              render(id, 0);
            }),
            button('↓', () => {
              move(draft, id, groupIndex, ids[index + 2]);
              render(id, 1);
            })
          ];
          tools[0].setAttribute('aria-label', menuText('move_up'));
          tools[1].setAttribute('aria-label', menuText('move_down'));
          tools[0].disabled = index === 0;
          tools[1].disabled = index === ids.length - 1;
          row.append(icon, name, ...tools, grip);
          group.append(row);
        });
        body.append(group);
      });
      const hint = document.createElement('p');
      hint.className = 'wb-menu-hint';
      hint.textContent = menuText('hint');
      body.append(hint);
      if (focusId) {
        const controls = body.querySelector(`[data-menu-id="${focusId}"]`).querySelectorAll('button');
        const idx = Math.min(actionIndex, controls.length - 1);
        (controls[idx].disabled ? controls[1 - idx] : controls[idx]).focus();
      }
    }

    const save = button(menuText('save'), () => {
      try {
        localStorage.setItem(storageKey, JSON.stringify(draft));
      } catch (_) {
        error.textContent = menuText('storage_unavailable');
        return;
      }
      applyLayout(draft);
      closeEditor();
    });
    save.className = 'wb-menu-save';
    const error = document.createElement('p');
    error.setAttribute('role', 'alert');
    actions.append(button(menuText('reset'), () => {
      draft = defaults.map(group => group.slice());
      render();
    }), button(menuText('cancel'), closeEditor), save);
    dialog.append(header, body, error, actions);
    menuOverlay = document.createElement('div');
    menuOverlay.className = 'wb-menu-overlay';
    menuOverlay.addEventListener('keydown', event => {
      if (event.key !== 'Tab') return;
      const focusables = Array.from(
        dialog.querySelectorAll('button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])')
      ).filter(item => item.getClientRects().length > 0);
      if (!focusables.length) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (event.shiftKey && (document.activeElement === first || document.activeElement === dialog)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    });
    menuOverlay.append(dialog);
    render();
    document.body.append(menuOverlay);
    dialog.focus();
  }

  trigger.addEventListener('click', () => {
    const open = !discoveryPinned;
    setDiscovery(open);
    discoveryPinned = open;
  });
  discover.addEventListener('pointerenter', event => {
    cancelDiscoveryClose();
    if (event.pointerType === 'mouse' && window.matchMedia('(min-width: 769px)').matches) setDiscovery(true);
  });
  discover.addEventListener('pointerleave', () => {
    if (discoveryPinned || discover.contains(document.activeElement)) return;
    cancelDiscoveryClose();
    if (UI_HOVER_CLOSE_DELAY_MS === null) {
      if (!discoveryPinned && !discover.matches(':hover') && !discover.contains(document.activeElement)) {
        setDiscovery(false);
      }
      return;
    }
    discoveryCloseTimer = setTimeout(() => {
      discoveryCloseTimer = null;
      if (!discoveryPinned && !discover.matches(':hover') && !discover.contains(document.activeElement)) {
        setDiscovery(false);
      }
    }, UI_HOVER_CLOSE_DELAY_MS);
  });
  document.addEventListener('click', event => {
    if (!discover.contains(event.target) || event.target.closest('.wb-discover-panel a')) setDiscovery(false);
  });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    if (dialog) {
      event.preventDefault();
      closeEditor();
      return;
    }
    if (!panel.hidden) {
      setDiscovery(false);
      trigger.focus();
    }
  });
  customize.addEventListener('click', () => {
    setDiscovery(false);
    openEditor();
  });

  function syncTabs(section, view) {
    const tabs = Array.from(section.querySelectorAll('[data-view]'));
    const current = tabs.find(link => link.dataset.view === view);
    section.hidden = !current;
    for (const link of tabs) {
      if (link === current) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    return Boolean(current);
  }

  // Loop 页头在场景、流水线两个视图常驻；视图归属与副标题中的当前页签名
  // 由这里显式声明。
  const LOOP_VIEWS = ['dash', 'pipe'];
  const LOOP_VIEW_LABELS = {
    dash: { zh: 'Loop', en: 'Loops' },
    pipe: { zh: '流水线', en: 'Pipeline' },
  };

  // 副标题尾部补「当前仓库 · 当前页签名」；仓库未选择时只保留 slogan。
  function syncLoopContext(section, view, active) {
    const ctx = section.querySelector('.wb-loop-context');
    if (!ctx) return;
    const label = LOOP_VIEW_LABELS[view];
    if (!active || !label) {
      ctx.hidden = true;
      return;
    }
    let repo = '';
    try {
      repo = (JSON.parse(sessionStorage.getItem('currentRepo')) || {}).fullName || '';
    } catch (_) {}
    if (!repo) {
      ctx.hidden = true;
      return;
    }
    const labelWrap = document.createElement('span');
    labelWrap.className = 'wb-label';
    for (const lang of ['zh', 'en']) {
      const span = document.createElement('span');
      span.lang = lang;
      span.textContent = label[lang];
      labelWrap.append(span);
    }
    ctx.replaceChildren(document.createTextNode(' · ' + repo + ' · '), labelWrap);
    ctx.hidden = false;
  }

  window.workbenchNavigation = {
    sync(view) {
      document.getElementById('mainView').dataset.workbenchView = view || '';
      document.getElementById('nav-settings-gitcode').classList.toggle('act', syncTabs(settings, view));
      const loopActive = LOOP_VIEWS.indexOf(view) !== -1;
      loop.hidden = !loopActive;
      links.get('nav-dash').classList.toggle('act', loopActive);
      syncLoopContext(loop, view, loopActive);
      if (view === 'observability') links.get('nav-obs-cockpit').classList.add('act');
      for (const control of document.querySelectorAll('#wbPrimary a, #wbDiscoverButton, .wb-settings-nav a')) {
        const lang = document.documentElement.lang.startsWith('en') ? 'en' : 'zh';
        const label = control.querySelector('[lang="' + lang + '"]').textContent;
        control.setAttribute('aria-label', label);
        control.title = label;
      }
      const teamSettings = document.getElementById('tbOrgBtn');
      const teamLabel = menuText('team_space_settings');
      teamSettings.setAttribute('aria-label', teamLabel);
      teamSettings.title = teamLabel;
      for (const link of document.querySelectorAll('.wb-nav a[href]')) {
        if (link.classList.contains('act')) link.setAttribute('aria-current', 'page');
        else link.removeAttribute('aria-current');
      }
      trigger.classList.toggle('act', Boolean(panel.querySelector('a.act')));
    }
  };
  applyLayout(readLayout());
})();
