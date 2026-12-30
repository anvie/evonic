window.initTrustedDestinations = function () {
    'use strict';
    const endpoint = '/api/admin/trusted-destinations';
    const form = document.getElementById('td-form');
    const rows = document.getElementById('td-rows');
    const status = document.getElementById('td-status');
    let editing = null;

    function message(text, error = false) {
        status.textContent = text;
        status.dataset.error = String(error);
    }

    function edit(rule) {
        editing = rule ? rule.id : null;
        form.reset();
        if (rule) {
            form.elements.origin.value = rule.origin;
            form.elements.credential.value = rule.credential;
            form.elements.enabled.checked = !!rule.enabled;
        }
        form.hidden = false;
        form.elements.origin.focus();
        message('');
    }

    function action(label, callback) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'sf-btn';
        button.textContent = label;
        button.onclick = callback;
        return button;
    }

    function render(rules) {
        rows.replaceChildren();
        if (!rules.length) {
            const cell = rows.insertRow().insertCell();
            cell.colSpan = 6;
            cell.className = 'sf-empty-cell';
            cell.textContent = 'No trusted destinations yet. Add one here or during approval.';
        }
        for (const rule of rules) {
            const row = rows.insertRow();
            row.insertCell().textContent = rule.origin;
            row.insertCell().textContent = rule.credential;
            const badge = document.createElement('span');
            badge.className = 'sf-badge sf-badge-' + (rule.enabled ? 'ok' : 'muted');
            badge.textContent = rule.enabled ? 'Active' : 'Disabled';
            row.insertCell().append(badge);
            const by = row.insertCell();
            by.textContent = rule.created_by;
            by.title = rule.created_at + ' UTC' + (rule.source_agent ? ' · Agent ' + rule.source_agent : '');
            row.insertCell().textContent = rule.last_used_at || 'Never';
            row.insertCell().append(
                action('Edit', () => edit(rule)),
                action(rule.enabled ? 'Disable' : 'Enable', () => request('PUT', rule.id, {
                    origin: rule.origin, credential: rule.credential, enabled: !rule.enabled
                })),
                action('Delete', () => {
                    if (confirm('Remove trust for ' + rule.credential + ' at ' + rule.origin + ' for all agents?')) {
                        request('DELETE', rule.id);
                    }
                })
            );
        }
    }

    async function request(method, id, data) {
        const controls = document.querySelectorAll('#safety-panel-trusted button');
        controls.forEach(b => b.disabled = true);
        message(method === 'GET' ? 'Loading destinations…' : 'Saving…');
        try {
            const res = await fetch(endpoint + (id ? '/' + id : ''), {
                method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
            });
            const result = await res.json();
            if (!res.ok) throw new Error(result.error || 'Unable to update destinations.');
            if (method === 'GET') {
                render(result.rules);
                message('');
            } else {
                form.hidden = true;
                await request('GET');
            }
        } catch (err) {
            message(err.message, true);
        } finally {
            controls.forEach(b => b.disabled = false);
        }
    }

    document.getElementById('td-add').onclick = () => edit(null);
    document.getElementById('td-cancel').onclick = () => { form.hidden = true; message(''); };
    form.onsubmit = e => {
        e.preventDefault();
        request(editing ? 'PUT' : 'POST', editing, {
            origin: form.elements.origin.value.trim(),
            credential: form.elements.credential.value.trim(),
            enabled: form.elements.enabled.checked
        });
    };
    request('GET');
};
