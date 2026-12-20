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
  let dialog;
  let menuOverlay;
  let discoveryPinned = false;

  function language(zh, en) {
    return document.documentElement.lang.startsWith('en') ? en : zh;
  }

  function button(label, action) {
    const element = document.createElement('button');
    element.type = 'button';
    element.textContent = label;
    element.addEventListener('click', action);
    return element;
  }

  function setDiscovery(open) {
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
    title.textContent = language('自定义菜单', 'Customize menu');
    const close = button('✕', closeEditor);
    close.className = 'wb-menu-close';
    close.setAttribute('aria-label', language('关闭', 'Close'));
    header.append(title, close);
    const body = document.createElement('div');
    body.className = 'wb-menu-body';
    const actions = document.createElement('footer');

    function render(focusId, actionIndex) {
      body.replaceChildren();
      draft.forEach((ids, groupIndex) => {
        const group = document.createElement('section');
        const heading = document.createElement('h3');
        heading.textContent = groupIndex ? language('发现', 'Discover') : language('一级菜单', 'Primary menu');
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
          tools[0].setAttribute('aria-label', language('上移', 'Move up'));
          tools[1].setAttribute('aria-label', language('下移', 'Move down'));
          tools[0].disabled = index === 0;
          tools[1].disabled = index === ids.length - 1;
          row.append(icon, name, ...tools, grip);
          group.append(row);
        });
        body.append(group);
      });
      const hint = document.createElement('p');
      hint.className = 'wb-menu-hint';
      hint.textContent = language(
        '拖动手柄可调整顺序或在「一级菜单 / 发现」间移动',
        'Drag handles to reorder or move between Primary menu / Discover'
      );
      body.append(hint);
      if (focusId) {
        const controls = body.querySelector(`[data-menu-id="${focusId}"]`).querySelectorAll('button');
        const idx = Math.min(actionIndex, controls.length - 1);
        (controls[idx].disabled ? controls[1 - idx] : controls[idx]).focus();
      }
    }

    const save = button(language('保存', 'Save'), () => {
      try {
        localStorage.setItem(storageKey, JSON.stringify(draft));
      } catch (_) {
        error.textContent = language('无法保存到浏览器，请检查存储权限。', 'Browser storage is unavailable.');
        return;
      }
      applyLayout(draft);
      closeEditor();
    });
    save.className = 'wb-menu-save';
    const error = document.createElement('p');
    error.setAttribute('role', 'alert');
    actions.append(button(language('恢复默认', 'Reset'), () => {
      draft = defaults.map(group => group.slice());
      render();
    }), button(language('取消', 'Cancel'), closeEditor), save);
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
    if (event.pointerType === 'mouse' && window.matchMedia('(min-width: 769px)').matches) setDiscovery(true);
  });
  discover.addEventListener('pointerleave', () => {
    if (!discoveryPinned && !discover.contains(document.activeElement)) setDiscovery(false);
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

  // Loop 页头在项目场景、流水线两个视图常驻；视图归属与副标题中的当前页签名
  // 由这里显式声明。
  const LOOP_VIEWS = ['dash', 'pipe'];
  const LOOP_VIEW_LABELS = {
    dash: { zh: '项目场景', en: 'Project scenarios' },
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
        const label = control.querySelector(language('[lang="zh"]', '[lang="en"]')).textContent;
        control.setAttribute('aria-label', label);
        control.title = label;
      }
      const teamSettings = document.getElementById('tbOrgBtn');
      const teamLabel = language('团队空间设置', 'Team space settings');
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
