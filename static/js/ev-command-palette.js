/**
 * ev-command-palette.js — Cmd/Ctrl+Shift+P jumps to any page or agent (ported from a sibling project's CommandPalette).
 * Pages come from the navbar links (plugins included) plus EXTRA_PAGES; agents are fetched once from /api/agents.
 * Cmd/Ctrl+K is not bound: the page search fields already own it (see ev-shortcuts.js).
 */
(function () {
    'use strict';
    var EXTRA_PAGES = [
        ['Workplaces', '/workplaces', 'remote tunnel bwrap'],
        ['History', '/history', 'evaluation runs'],
        ['Safety', '/system/safety', 'guard approval rules'],
        ['Models', '/system/models', 'llm provider'],
        ['Update', '/system/update', 'upgrade version'],
        ['Evaluation settings', '/evaluate/settings', ''],
        ['Evaluation domains', '/evaluate/domains', ''],
        ['Evaluators', '/evaluate/evaluators', '']
    ];

    function fold(s) { return String(s || '').toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, ''); }
    function esc(w) { return w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }

    /** Lower is better; null when a query word is missing. */
    function matchScore(cmd, query) {
        var words = fold(query).split(/\s+/).filter(Boolean);
        var label = fold(cmd.label);
        var hay = label + ' ' + fold(cmd.keywords) + ' ' + fold(cmd.group);
        var score = 0;
        for (var i = 0; i < words.length; i++) {
            var w = words[i];
            if (hay.indexOf(w) < 0) return null;
            score += label.indexOf(w) === 0 ? 0 : new RegExp('(^|[^a-z0-9])' + esc(w)).test(label) ? 1 : label.indexOf(w) >= 0 ? 2 : 3;
        }
        return score;
    }
    function searchCommands(cmds, query, limit) {
        limit = limit || 60;
        if (!query.trim()) return cmds.slice(0, limit);
        return cmds.map(function (c, i) { return { c: c, i: i, s: matchScore(c, query) }; })
            .filter(function (x) { return x.s !== null; })
            .sort(function (a, b) { return a.s - b.s || a.i - b.i; })
            .slice(0, limit).map(function (x) { return x.c; });
    }

    var SVG = 'http://www.w3.org/2000/svg';
    // Icon bodies (24px grid, stroke); nav icons are cloned from the navbar itself.
    var IC = {
        plus: '<path d="M12 5v14"/><path d="M5 12h14"/>',
        import: '<path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M5 21h14"/>',
        sidebar: '<rect x="3" y="3" width="18" height="18" rx="4"/><path d="M9 3v18"/>',
        keys: '<rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M8 14h8"/>',
        theme: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
        logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="m16 17 5-5-5-5"/><path d="M21 12H9"/>',
        plug: '<path d="M12 22v-5"/><path d="M9 8V2"/><path d="M15 8V2"/><path d="M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8Z"/>',
        agent: '<path d="M12 8V4H8"/><rect width="16" height="12" x="4" y="8" rx="2"/><path d="M15 13v2"/><path d="M9 13v2"/>',
        page: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/>'
    };
    // key -> action. path+fn: open a modal on that page. Only these keys can be replayed from ?cmd= (never toggles or logout).
    var ACTIONS = [
        { key: 'new-agent', label: 'Create agent', icon: 'plus', path: '/agents', fn: 'showCreateAgentModal', keywords: 'new add agent' },
        { key: 'import-agent', label: 'Import agent', icon: 'import', path: '/agents', fn: 'showImportAgentModal', keywords: 'upload json' },
        { key: 'new-workplace', label: 'Create workplace', icon: 'plus', path: '/agents', fn: 'showCreateWorkplaceModal', keywords: 'new add remote' },
        { key: 'new-schedule', label: 'Create schedule', icon: 'plus', path: '/scheduler', fn: 'openCreateModal', keywords: 'new add cron job task' }
    ];
    function actionFor(key, pathname) {
        for (var i = 0; i < ACTIONS.length; i++) if (ACTIONS[i].key === key && ACTIONS[i].path === pathname) return ACTIONS[i];
        return null;
    }
    // In-place commands: never reachable from a URL.
    var LOCAL = [
        { label: 'Toggle agent sidebar', icon: 'sidebar', keywords: 'panel', run: function () { if (typeof toggleSidebar === 'function') toggleSidebar(); } },
        { label: 'Toggle dark mode', icon: 'theme', keywords: 'theme light appearance', run: function () { if (window.EvTheme) EvTheme.set({ mode: EvTheme.get().isDark ? 'light' : 'dark' }); } },
        { label: 'Keyboard shortcuts', icon: 'keys', keywords: 'keys help', run: function () { if (window.EvShortcuts) EvShortcuts.sheet(); } },
        { label: 'Log out', icon: 'logout', keywords: 'sign out', href: '/logout' }
    ];
    function icon(c) {
        var svg = document.createElementNS(SVG, 'svg');
        svg.setAttribute('class', 'ev-cmd-ic');
        svg.setAttribute('viewBox', '0 0 24 24');
        svg.setAttribute('fill', 'none');
        svg.setAttribute('stroke', 'currentColor');
        svg.setAttribute('stroke-width', '2');
        svg.setAttribute('stroke-linecap', 'round');
        svg.setAttribute('stroke-linejoin', 'round');
        svg.setAttribute('aria-hidden', 'true');
        svg.innerHTML = c.svg || IC[c.icon] || IC.page; // constant strings or cloned nav-icon markup only
        return svg;
    }

    var dlg, input, list, query = '', active = 0, results = [], agents = null, loading = false;

    function pageCommands() {
        var seen = {}, out = [];
        function add(label, href, group, kw, svg) {
            if (!label || !href || seen[href]) return;
            seen[href] = 1;
            out.push({ label: label, href: href, group: group, keywords: kw || '', svg: svg, icon: svg ? '' : 'plug' });
        }
        document.querySelectorAll('#site-nav a[href]').forEach(function (a) {
            var href = a.getAttribute('href');
            if (/^\/(logout)?$/.test(href) && href !== '/') return;
            var l = a.querySelector('.nav-label');
            var ic = a.querySelector('svg.nav-ic');
            add(l ? l.textContent.trim() : a.textContent.trim(), href, 'Pages', '', ic ? ic.innerHTML : '');
        });
        EXTRA_PAGES.forEach(function (p) { add(p[0], p[1], 'Pages', p[2]); });
        out.forEach(function (c) { if (!c.svg && c.icon === 'plug' && c.href.indexOf('/plugins') !== 0 && !document.querySelector('#site-nav .nav-dd-menu a[href="' + c.href + '"]')) c.icon = 'page'; });
        return out;
    }
    function allCommands() {
        var agentCmds = (agents || []).map(function (a) {
            return { label: a.name || a.id, href: '/agents/' + encodeURIComponent(a.id), group: 'Agents', icon: 'agent', keywords: 'agent ' + a.id };
        });
        var actions = ACTIONS.map(function (a) { return { label: a.label, group: 'Actions', icon: a.icon, keywords: a.keywords, action: a }; })
            .concat(LOCAL.map(function (a) { return { label: a.label, group: 'Actions', icon: a.icon, keywords: a.keywords, run: a.run, href: a.href }; }));
        return actions.concat(pageCommands(), agentCmds);
    }

    function render() {
        results = searchCommands(allCommands(), query);
        if (active >= results.length) active = 0;
        list.textContent = '';
        if (!results.length) {
            var empty = document.createElement('li');
            empty.className = 'ev-cmd-empty';
            empty.textContent = agents ? 'No matches.' : 'Loading…';
            list.appendChild(empty);
            return;
        }
        results.forEach(function (c, i) {
            if (!query.trim() && (i === 0 || results[i - 1].group !== c.group)) {
                var h = document.createElement('li');
                h.setAttribute('role', 'presentation');
                h.className = 'ev-cmd-group';
                h.textContent = c.group;
                list.appendChild(h);
            }
            var li = document.createElement('li');
            li.id = 'ev-cmd-' + i;
            li.setAttribute('role', 'option');
            li.setAttribute('aria-selected', i === active ? 'true' : 'false');
            li.className = 'ev-cmd-item';
            var s = document.createElement('span');
            s.className = 'ev-cmd-label';
            s.textContent = c.label;
            li.insertBefore(icon(c), null);
            li.appendChild(s);
            if (query.trim()) {
                var g = document.createElement('span');
                g.className = 'ev-cmd-hint';
                g.textContent = c.group;
                li.appendChild(g);
            }
            li.addEventListener('click', function () { run(c); });
            li.addEventListener('mousemove', function () { if (active !== i) { active = i; mark(false); } });
            list.appendChild(li);
        });
        input.setAttribute('aria-activedescendant', 'ev-cmd-' + active);
    }
    function mark(scroll) {
        list.querySelectorAll('[role=option]').forEach(function (li, i) { li.setAttribute('aria-selected', i === active ? 'true' : 'false'); });
        input.setAttribute('aria-activedescendant', 'ev-cmd-' + active);
        var el = scroll && document.getElementById('ev-cmd-' + active);
        if (el) el.scrollIntoView({ block: 'nearest' });
    }
    function runAction(a) {
        if (location.pathname === a.path && typeof window[a.fn] === 'function') window[a.fn]();
        else location.href = a.path + '?cmd=' + a.key;
    }
    function run(c) {
        if (!c) return;
        dlg.close();
        if (c.action) runAction(c.action);
        else if (c.run) c.run();
        else location.href = c.href;
    }

    function load() {
        if (agents || loading) return;
        loading = true;
        fetch('/api/agents').then(function (r) { return r.ok ? r.json() : { agents: [] }; })
            .then(function (d) { agents = d.agents || []; if (dlg.open) render(); })
            .catch(function () { agents = []; if (dlg.open) render(); })
            .then(function () { loading = false; });
    }

    function build() {
        dlg = document.createElement('dialog');
        dlg.className = 'ev-modal ev-cmd';
        dlg.setAttribute('aria-label', 'Command palette');
        dlg.innerHTML = '<div class="ev-cmd-bar"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>' +
            '<input type="text" role="combobox" aria-expanded="true" aria-controls="ev-cmd-list" aria-label="Search pages or agents" placeholder="Search pages and agents…" autocomplete="off"><kbd class="ev-kbd">Esc</kbd></div>' +
            '<ul id="ev-cmd-list" role="listbox" aria-label="Results"></ul>';
        document.body.appendChild(dlg);
        input = dlg.querySelector('input');
        list = dlg.querySelector('ul');
        input.addEventListener('input', function () { query = input.value; active = 0; render(); });
        input.addEventListener('keydown', function (e) {
            if (e.isComposing) return;
            if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault();
                if (!results.length) return;
                active = (active + (e.key === 'ArrowDown' ? 1 : results.length - 1)) % results.length;
                mark(true);
            } else if (e.key === 'Enter') { e.preventDefault(); run(results[active]); }
        });
        dlg.addEventListener('mousedown', function (e) { if (e.target === dlg) dlg.close(); }); // backdrop click
    }

    function open() {
        if (!dlg) build();
        if (dlg.open) return;
        query = input.value = ''; active = 0;
        dlg.showModal();
        render();
        input.focus();
        load();
    }

    document.addEventListener('keydown', function (e) {
        if ((e.metaKey || e.ctrlKey) && e.shiftKey && !e.altKey && e.key.toLowerCase() === 'p' && document.querySelector('[data-cmd-palette]')) {
            e.preventDefault();
            if (dlg && dlg.open) dlg.close(); else open();
        }
    });
    document.addEventListener('click', function (e) { if (e.target.closest && e.target.closest('[data-cmd-palette]')) open(); });

    document.addEventListener('DOMContentLoaded', function () {
        var u = new URL(location.href), a = actionFor(u.searchParams.get('cmd'), u.pathname);
        if (!a) return;
        u.searchParams.delete('cmd');
        history.replaceState(null, '', u); // refresh must not reopen it
        if (typeof window[a.fn] === 'function') window[a.fn]();
    });

    window.EvCommandPalette = { actionFor: actionFor, open: open, matchScore: matchScore, searchCommands: searchCommands };
})();
