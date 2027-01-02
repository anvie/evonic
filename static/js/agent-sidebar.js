/**
 * Agent Sidebar — persistent left sidebar across all Evonic pages.
 * Shows agent avatars sorted by recent activity, with busy-state indicators,
 * hover tooltips, and click-to-navigate to agent detail chat tab.
 */

/** Simple hash function for deterministic avatar background colors */
function _sidebarHash(str) {
    var h = 0;
    for (var i = 0; i < str.length; i++) {
        h = ((h << 5) - h) + str.charCodeAt(i);
        h |= 0;
    }
    return Math.abs(h);
}

/** HSL color palette for avatar backgrounds — vibrant, dark-friendly */
var _AVATAR_COLORS = [
    'hsl(200, 70%, 40%)',
    'hsl(260, 60%, 45%)',
    'hsl(330, 60%, 42%)',
    'hsl(160, 55%, 35%)',
    'hsl(30, 70%, 38%)',
    'hsl(290, 50%, 40%)',
    'hsl(80, 50%, 32%)',
    'hsl(10, 65%, 40%)',
];

function _sidebarAvatarColor(agentId) {
    return _AVATAR_COLORS[_sidebarHash(agentId) % _AVATAR_COLORS.length];
}

/** --- Unread state (persists across page navigations via sessionStorage) --- */
var _UNREAD_KEY = 'evonic_unread_agents';

/** Last unseen final-response payload per agent: { agentId: {agent_name, response, session_id, external_user_id} } */
var _UNREAD_PAYLOAD_KEY = 'evonic_unread_payloads';

function _getUnreadSet() {
    try {
        return new Set(JSON.parse(sessionStorage.getItem(_UNREAD_KEY) || '[]'));
    } catch (_) { return new Set(); }
}

function _markUnread(agentId) {
    try {
        var s = _getUnreadSet();
        s.add(agentId);
        sessionStorage.setItem(_UNREAD_KEY, JSON.stringify(Array.from(s)));
    } catch (_) {}
}

function _getUnreadPayloads() {
    try {
        return JSON.parse(sessionStorage.getItem(_UNREAD_PAYLOAD_KEY) || '{}') || {};
    } catch (_) { return {}; }
}

function _storeUnreadPayload(agentId, payload) {
    try {
        var map = _getUnreadPayloads();
        map[agentId] = {
            agent_name: payload.agent_name || '',
            // Bubble shows ~140 chars; cap stored text to protect sessionStorage quota
            response: String(payload.response || '').substring(0, 500),
            session_id: payload.session_id || '',
            external_user_id: payload.external_user_id || ''
        };
        sessionStorage.setItem(_UNREAD_PAYLOAD_KEY, JSON.stringify(map));
    } catch (_) {}
}

function _getUnreadPayload(agentId) {
    var p = _getUnreadPayloads()[agentId];
    return (p && p.response) ? p : null;
}

function _clearUnread(agentId) {
    try {
        var s = _getUnreadSet();
        s.delete(agentId);
        sessionStorage.setItem(_UNREAD_KEY, JSON.stringify(Array.from(s)));
    } catch (_) {}
    try {
        var map = _getUnreadPayloads();
        delete map[agentId];
        sessionStorage.setItem(_UNREAD_PAYLOAD_KEY, JSON.stringify(map));
    } catch (_) {}
    var avatar = document.querySelector(
        '#agent-sidebar .agent-avatar[data-agent-id="' + CSS.escape(agentId) + '"]'
    );
    if (avatar) avatar.removeAttribute('data-unread');
}

/** Update which avatar has the .selected ring based on current URL */
function _updateSelectedAvatar() {
    var match = window.location.pathname.match(/^\/agents\/([^/]+)/);
    var currentId = match ? decodeURIComponent(match[1]) : null;
    document.querySelectorAll('#agent-sidebar .agent-avatar').forEach(function (el) {
        el.classList.toggle('selected', currentId !== null && el.getAttribute('data-agent-id') === currentId);
    });
}

/**
 * Navigate to an agent's chat tab. On agent detail pages softSwitchAgent()
 * swaps the page in place without a full reload; everywhere else (and on
 * soft-switch failure) fall back to a normal navigation.
 */
function _navigateToAgentChat(agentId) {
    _clearUnread(agentId);
    dismissBubble(agentId);
    var dest = '/agents/' + encodeURIComponent(agentId) + '#chat';
    if (typeof window.softSwitchAgent === 'function') {
        // softSwitchAgent manages its own loading bar across the in-place swap
        window.softSwitchAgent(agentId).then(function (ok) {
            if (ok) {
                _updateSelectedAvatar();
            } else {
                window.location = dest;
            }
        });
    } else {
        // Full navigation: show the bar until the new page replaces it
        if (window.startNavProgress) window.startNavProgress();
        window.location = dest;
    }
}

/** Current tooltip element reference */
var _currentTooltip = null;

// Keep live events in arrival order while a sidebar snapshot is in flight.
var _sidebarActivity = new Set();
var _sidebarRefreshTimer;
var _sidebarRequest = null;
var _sidebarMoves = new WeakMap();

function _promoteAgent(agentId) {
    var sidebar = document.getElementById('agent-sidebar');
    if (!sidebar || !agentId) return;
    var avatar = sidebar.querySelector('.agent-avatar[data-agent-id="' + CSS.escape(agentId) + '"]');
    if (!avatar || _sidebarRequest || _sidebarRefreshTimer) {
        _sidebarActivity.delete(agentId);
        _sidebarActivity.add(agentId);
    }
    if (!avatar) {
        // The agent may have just entered the configured top N.
        if (!_sidebarRefreshTimer) _sidebarRefreshTimer = setTimeout(fetchSidebarAgents, 150);
        return;
    }
    if (sidebar.firstElementChild === avatar) return;
    _moveSidebarAvatars(sidebar, function () { sidebar.prepend(avatar); });
}

function _moveSidebarAvatars(sidebar, reorder) {
    // Measure the current visual positions, including any unfinished move.
    var before = new Map();
    sidebar.querySelectorAll('.agent-avatar').forEach(function (avatar) {
        before.set(avatar, avatar.getBoundingClientRect().top);
    });
    before.forEach(function (_, avatar) {
        var move = _sidebarMoves.get(avatar);
        if (move) move.cancel();
    });
    hideTooltip();
    reorder();
    if (!before.size) return;

    var animate = !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var moves = [];
    Array.from(sidebar.children).forEach(function (avatar) {
        var entry = _activeBubbles[avatar.dataset.agentId];
        if (entry) _positionBubble(entry.element, avatar);
        if (!animate || !avatar.animate) return;
        var delta = before.has(avatar)
            ? before.get(avatar) - avatar.getBoundingClientRect().top
            : sidebar.clientHeight;
        if (delta) moves.push([avatar, delta]);
    });
    moves.forEach(function ([avatar, delta]) {
        // Independent translate leaves the hover scale intact.
        var z = delta > 0 ? 1 : 0;
        _sidebarMoves.set(avatar, avatar.animate([
            { translate: '0 ' + delta + 'px', zIndex: z },
            { translate: '0 0', zIndex: z }
        ], { duration: 340, easing: 'cubic-bezier(.22,.8,.3,1)' }));
    });
}

async function fetchSidebarAgents() {
    clearTimeout(_sidebarRefreshTimer);
    _sidebarRefreshTimer = null;
    var request = fetch('/api/dashboard/sidebar', { credentials: 'same-origin' });
    _sidebarRequest = request;
    try {
        var resp = await request;
        if (!resp.ok) return;
        var data = await resp.json();
        if (request !== _sidebarRequest) return;
        var agents = data.agents || [];
        var recent = Array.from(_sidebarActivity).reverse();
        var rank = new Map(recent.map(function (id, index) { return [id, index]; }));
        agents.sort(function (a, b) {
            return (rank.get(a.id) ?? recent.length) - (rank.get(b.id) ?? recent.length);
        });
        renderSidebar(agents);
    } catch (e) {
        console.warn('[agent-sidebar] fetch failed:', e);
    } finally {
        if (request === _sidebarRequest) {
            _sidebarRequest = null;
            if (!_sidebarRefreshTimer) _sidebarActivity.clear();
        }
    }
}

/** Reuse avatars so live indicators, listeners and pending busy timers survive. */
function renderSidebar(agents) {
    var sidebar = document.getElementById('agent-sidebar');
    if (!sidebar) return;

    var existing = new Map();
    sidebar.querySelectorAll('.agent-avatar').forEach(function (avatar) {
        existing.set(avatar.dataset.agentId, avatar);
    });
    var avatars = agents.map(function (agent) {
        var current = existing.get(agent.id);
        if (current) {
            existing.delete(agent.id);
            return current;
        }

        var avatar = document.createElement('div');
        avatar.className = 'agent-avatar';
        avatar.setAttribute('data-agent-id', agent.id);
        avatar.setAttribute('data-busy', agent.busy ? 'true' : 'false');
        // A question may already be waiting (buffered realtime event or the
        // pending_agents resync) before this avatar was rendered.
        if (_askPending[agent.id]) avatar.setAttribute('data-asking', 'true');
        if (_getUnreadSet().has(agent.id)) avatar.setAttribute('data-unread', 'true');
        avatar.setAttribute('title', agent.name);

        // Always render the avatar image: the route serves the uploaded avatar, or an abstract one
        // generated from the agent's name when none was uploaded.
        var img = document.createElement('img');
        img.src = '/api/agents/' + encodeURIComponent(agent.id) + '/avatar?size=small';
        img.alt = agent.name;
        img.className = 'agent-avatar-img';
        img.onerror = function () {
            // Fallback to initial letter on load error
            img.style.display = 'none';
            var fallback = document.createElement('span');
            fallback.textContent = agent.name.charAt(0).toUpperCase();
            avatar.appendChild(fallback);
            avatar.style.backgroundColor = _sidebarAvatarColor(agent.id);
        };
        avatar.appendChild(img);

        avatar.addEventListener('click', function () {
            // Mobile has no hover: first tap on an unread avatar shows the
            // final-response bubble (tap the bubble to open its session);
            // tapping the avatar again navigates to agent detail as usual.
            if (window.innerWidth <= 768) {
                var payload = avatar.hasAttribute('data-unread') ? _getUnreadPayload(agent.id) : null;
                if (payload && !_activeBubbles[agent.id]) {
                    showBubblePopup(agent.id, payload.agent_name || agent.name,
                        payload.response, payload.session_id, payload.external_user_id,
                        { hover: true });
                    return;
                }
            }
            _navigateToAgentChat(agent.id);
        });

        avatar.addEventListener('mouseenter', function (e) {
            // Skip tooltip popup on mobile — tap goes directly to agent detail
            if (window.innerWidth <= 768) return;
            // Unseen final response: show its callout instead of the agent
            // tooltip so the user can click through to the session page.
            var payload = avatar.hasAttribute('data-unread') ? _getUnreadPayload(agent.id) : null;
            if (payload) {
                var entry = _activeBubbles[agent.id];
                if (entry && entry.hover) {
                    _cancelBubbleDismiss(agent.id);
                } else {
                    showBubblePopup(agent.id, payload.agent_name || agent.name,
                        payload.response, payload.session_id, payload.external_user_id,
                        { hover: true });
                }
                return;
            }
            showTooltip(e, agent);
        });

        avatar.addEventListener('mouseleave', function () {
            hideTooltip();
            // On mobile the bubble stays until the user taps it, the avatar,
            // or anywhere outside (synthetic mouseleave from taps must not
            // dismiss it before the user can tap the bubble).
            if (window.innerWidth <= 768) return;
            var entry = _activeBubbles[agent.id];
            if (entry && entry.hover) {
                _scheduleBubbleDismiss(agent.id, _BUBBLE_HOVER_GRACE);
            }
        });
        return avatar;
    });

    _moveSidebarAvatars(sidebar, function () {
        existing.forEach(function (_, id) { dismissBubble(id); });
        sidebar.replaceChildren(...avatars);
    });

    agents.forEach(function (agent) {
        var pending = _pendingBusyState[agent.id];
        if (pending && pending.busy !== !!agent.busy) {
            updateBusyAvatar({ agent_id: agent.id, busy: pending.busy });
        }
        delete _pendingBusyState[agent.id];
    });
    _applySidebarState();
    _updateSelectedAvatar();
}

/** Create and position tooltip */
function showTooltip(e, agent) {
    hideTooltip();

    var tooltip = document.createElement('div');
    tooltip.className = 'agent-sidebar-tooltip';

    var nameEl = document.createElement('span');
    nameEl.className = 'tt-name';
    nameEl.textContent = agent.name;

    var descEl = document.createElement('span');
    descEl.className = 'tt-desc';
    descEl.textContent = agent.description || '';

    var badge = document.createElement('span');
    var avatarEl = e.currentTarget;
    var asking = !!(avatarEl && avatarEl.getAttribute('data-asking') === 'true');
    var busy = !!(avatarEl && avatarEl.getAttribute('data-busy') === 'true');
    badge.className = 'tt-badge ' + (asking ? 'asking' : (busy ? 'busy' : 'idle'));
    badge.textContent = asking ? 'Needs input' : (busy ? 'Busy' : 'Idle');

    tooltip.appendChild(nameEl);
    if (agent.description) tooltip.appendChild(descEl);
    tooltip.appendChild(badge);

    document.body.appendChild(tooltip);

    // Position to the right of the avatar
    var avatarRect = e.currentTarget.getBoundingClientRect();
    var top = avatarRect.top + avatarRect.height / 2 - tooltip.offsetHeight / 2;

    // Keep tooltip within viewport vertically
    if (top < 8) top = 8;
    if (top + tooltip.offsetHeight > window.innerHeight - 8) {
        top = window.innerHeight - tooltip.offsetHeight - 8;
    }

    tooltip.style.left = (avatarRect.right + 10) + 'px';
    tooltip.style.top = top + 'px';

    _currentTooltip = tooltip;
}

/** Remove tooltip */
function hideTooltip() {
    if (_currentTooltip) {
        _currentTooltip.remove();
        _currentTooltip = null;
    }
}

/** Active bubble popup map: agentId -> { element, timer, hover } */
var _activeBubbles = {};

/** Maximum characters to show in the bubble preview */
var _BUBBLE_MAX_CHARS = 140;

/** Auto-dismiss timeout in milliseconds */
var _BUBBLE_TIMEOUT = 7000;

/** Grace period for hover bubbles — lets the pointer cross the gap from avatar to bubble */
var _BUBBLE_HOVER_GRACE = 300;

/** (Re)schedule dismissal of an active bubble after delayMs */
function _scheduleBubbleDismiss(agentId, delayMs) {
    var entry = _activeBubbles[agentId];
    if (!entry) return;
    clearTimeout(entry.timer);
    entry.timer = setTimeout(function () {
        dismissBubble(agentId);
    }, delayMs);
}

/** Cancel a pending bubble dismissal (pointer re-entered avatar or bubble) */
function _cancelBubbleDismiss(agentId) {
    var entry = _activeBubbles[agentId];
    if (entry) clearTimeout(entry.timer);
}

/**
 * Strip markdown artifacts from text for plain-text snippet display.
 * Not a full parser — just removes common markers so the bubble preview
 * reads cleanly (it is never rendered as markdown).
 */
function _stripMarkdown(text) {
    if (!text) return '';
    return text
        // HTML tags
        .replace(/<\/?[a-z][^>]*>/gi, '')
        // Code fence lines (keep the code text itself)
        .replace(/```[^\n]*\n?/g, '')
        // Inline code
        .replace(/`([^`]+)`/g, '$1')
        // Images (before links)
        .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
        // Links
        .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
        // Headings
        .replace(/^#{1,6}\s+/gm, '')
        // Blockquotes
        .replace(/^>\s?/gm, '')
        // List markers
        .replace(/^\s*([-*+]|\d+\.)\s+/gm, '')
        // Horizontal rules (before bold/italic so *** and ___ are fully stripped)
        .replace(/^(\s*[-*_]){3,}\s*$/gm, '')
        // Bold with ** (non-greedy, handles nested italic)
        .replace(/\*\*(.*?)\*\*/g, '$1')
        // Bold with __ (requires word boundary to avoid matching __init__ etc.)
        .replace(/(^|\s)__([^_]+)__(?=\s|$|[.,;:!?)])/g, '$1$2')
        // Italic with * (rarely conflicts with identifiers)
        .replace(/\*([^*]+)\*/g, '$1')
        // Italic with _ (requires word boundary to avoid matching file_names)
        .replace(/(^|\s)_([^_]+)_(?=\s|$|[.,;:!?)])/g, '$1$2')
        // Collapse whitespace — the preview is a one-line snippet
        .replace(/\s+/g, ' ')
        .trim();
}

/**
 * Truncate text to a maximum length at a word boundary.
 * Returns the truncated text with ellipsis if shortened.
 */
function _truncatePreview(text, maxLen) {
    if (!text) return '';
    text = text.trim();
    if (text.length <= maxLen) return text;

    // Try to break at the last space within the limit
    var truncated = text.substring(0, maxLen);
    var lastSpace = truncated.lastIndexOf(' ');
    if (lastSpace > maxLen * 0.6) {
        truncated = truncated.substring(0, lastSpace);
    }
    // Remove trailing punctuation before ellipsis
    truncated = truncated.replace(/[,;:.!?\\-]+$/, '');
    return truncated + '…';
}

/**
 * Dismiss a bubble popup for the given agent ID.
 * If no agentId is given, dismiss all bubbles.
 */
function dismissBubble(agentId) {
    if (agentId) {
        var entry = _activeBubbles[agentId];
        if (entry) {
            clearTimeout(entry.timer);
            entry.element.remove();
            delete _activeBubbles[agentId];
        }
    } else {
        Object.keys(_activeBubbles).forEach(function (id) {
            dismissBubble(id);
        });
    }
}

/**
 * Show a bubble popup next to an agent's avatar in the sidebar.
 * The bubble displays a truncated preview of the agent's final response.
 * Clicking the bubble navigates to the session page (when available) or the
 * agent detail chat tab.
 * opts.hover: bubble was opened by hovering an unread avatar — it stays up
 * while the pointer is over the avatar or the bubble instead of auto-dismissing.
 */
function showBubblePopup(agentId, agentName, response, sessionId, externalUserId, opts) {
    var avatar = document.querySelector(
        '#agent-sidebar .agent-avatar[data-agent-id="' + CSS.escape(agentId) + '"]'
    );
    if (!avatar) return;

    // Dismiss any existing bubble for this agent
    dismissBubble(agentId);

    var preview = _truncatePreview(_stripMarkdown(response), _BUBBLE_MAX_CHARS);
    if (!preview) return;

    var bubble = document.createElement('div');
    bubble.className = 'agent-bubble-popup';
    if (sessionId) bubble.setAttribute('data-session-id', sessionId);
    if (externalUserId) bubble.setAttribute('data-external-user-id', externalUserId);

    // Arrow pointing left toward the avatar
    var arrow = document.createElement('div');
    arrow.className = 'agent-bubble-arrow';

    // Header with agent name
    var header = document.createElement('div');
    header.className = 'agent-bubble-header';
    header.textContent = agentName || agentId;

    // Body with truncated response
    var body = document.createElement('div');
    body.className = 'agent-bubble-body';
    body.textContent = preview;

    // Close button
    var closeBtn = document.createElement('button');
    closeBtn.className = 'agent-bubble-close';
    closeBtn.innerHTML = '×';
    closeBtn.setAttribute('aria-label', 'Dismiss');
    closeBtn.addEventListener('click', function (e) {
        e.stopPropagation();
        _clearUnread(agentId);
        dismissBubble(agentId);
    });

    bubble.appendChild(arrow);
    bubble.appendChild(header);
    bubble.appendChild(body);
    bubble.appendChild(closeBtn);

    // Click on bubble (not on close button) navigates to agent chat
    bubble.addEventListener('click', function (e) {
        if (e.target === closeBtn) return;
        dismissBubble(agentId);
        var bubbleSessionId = bubble.getAttribute('data-session-id');
        var externalUserId = bubble.getAttribute('data-external-user-id');
        if (bubbleSessionId && externalUserId !== 'web_test') {
            _clearUnread(agentId);
            sessionStorage.setItem('evonic_last_session', bubbleSessionId);
            window.location = '/sessions';
        } else {
            _navigateToAgentChat(agentId);
        }
    });

    document.body.appendChild(bubble);

    _positionBubble(bubble, avatar);

    // Fade in
    requestAnimationFrame(function () {
        bubble.classList.add('bubble-visible');
    });

    if (opts && opts.hover) {
        // Hover mode: no auto-dismiss; pointer entering the bubble keeps it
        // alive, leaving it schedules dismissal after the grace period.
        _activeBubbles[agentId] = { element: bubble, timer: null, hover: true };
        bubble.addEventListener('mouseenter', function () {
            _cancelBubbleDismiss(agentId);
        });
        bubble.addEventListener('mouseleave', function () {
            if (window.innerWidth <= 768) return;
            _scheduleBubbleDismiss(agentId, _BUBBLE_HOVER_GRACE);
        });
    } else {
        // Push mode (real-time event): auto-dismiss after the timeout
        var timer = setTimeout(function () {
            dismissBubble(agentId);
        }, _BUBBLE_TIMEOUT);
        _activeBubbles[agentId] = { element: bubble, timer: timer };
    }
}

function _positionBubble(bubble, avatar) {
    // Position the bubble to the right of the avatar
    var avatarRect = avatar.getBoundingClientRect();
    var bubbleLeft = avatarRect.right + 12;
    // Anchor to the destination even while the avatar is moving.
    var sidebar = avatar.parentElement;
    var bubbleTop = sidebar.getBoundingClientRect().top + avatar.offsetTop
        - sidebar.scrollTop + avatar.offsetHeight / 2 - 30;

    // Keep within viewport
    if (bubbleLeft + 280 > window.innerWidth - 12) {
        bubbleLeft = avatarRect.left - 280 - 12;
        bubble.classList.add('bubble-left');
    }
    if (bubbleTop < 8) bubbleTop = 8;
    if (bubbleTop + 80 > window.innerHeight - 8) {
        bubbleTop = window.innerHeight - 88;
    }

    bubble.style.left = bubbleLeft + 'px';
    bubble.style.top = bubbleTop + 'px';
}

/**
 * Global click handler: dismiss any visible bubble when user clicks outside it.
 */
document.addEventListener('click', function (e) {
    var clickedOnBubble = e.target.closest('.agent-bubble-popup');
    var clickedOnAvatar = e.target.closest('#agent-sidebar .agent-avatar');
    if (!clickedOnBubble && !clickedOnAvatar) {
        dismissBubble();
    }
});

/**
 * Handle an agent_turn_complete event: mark the agent unread, persist the
 * final-response payload (for re-showing the bubble on avatar hover), and
 * show the push bubble — unless the user is already on that agent's page.
 */
function _onTurnComplete(payload) {
    _promoteAgent(payload.agent_id);
    if (window.location.pathname === '/agents/' + payload.agent_id) return;
    _markUnread(payload.agent_id);
    _storeUnreadPayload(payload.agent_id, payload);
    var av = document.querySelector('#agent-sidebar .agent-avatar[data-agent-id="' + CSS.escape(payload.agent_id) + '"]');
    if (av) av.setAttribute('data-unread', 'true');
    showBubblePopup(payload.agent_id, payload.agent_name, payload.response, payload.session_id, payload.external_user_id);
}

/** Subscribe via shared RealtimeClient for real-time busy state updates and turn-complete notifications */
var _busySSE = null;
var _busyReconnectTimer = null;
var _busyClearTimers = {};  // agent_id -> setTimeout id for minimum busy-hold debounce
var BUSY_HOLD_MS = 300;    // minimum visible duration for the spinning ring

/** Busy events received before the avatar was rendered (page-load race). */
var _pendingBusyState = {};  // agent_id -> { busy: bool, ts: number }

function updateBusyAvatar(payload) {
    if (!payload || !payload.agent_id) return;
    var avatar = document.querySelector(
        '#agent-sidebar .agent-avatar[data-agent-id="' + CSS.escape(payload.agent_id) + '"]'
    );
    if (!avatar) {
        // Page-load race: the sidebar is still showing skeleton placeholders,
        // so there is no avatar to apply this event to yet. Buffer it instead
        // of dropping it — renderSidebar() applies pending state as soon as
        // the avatar exists. Without this, a busy event that arrives during
        // page load is lost forever and the spinning ring never appears, even
        // though the agent was working (inconsistent ring on refresh).
        _pendingBusyState[payload.agent_id] = { busy: !!payload.busy, ts: Date.now() };
        return;
    }
    delete _pendingBusyState[payload.agent_id];
    if (payload.busy) {
        // Cancel any pending clear — agent is still busy
        if (_busyClearTimers[payload.agent_id]) {
            clearTimeout(_busyClearTimers[payload.agent_id]);
            delete _busyClearTimers[payload.agent_id];
        }
        avatar.setAttribute('data-busy', 'true');
    } else {
        // Cancel any previous pending clear for this agent
        if (_busyClearTimers[payload.agent_id]) {
            clearTimeout(_busyClearTimers[payload.agent_id]);
        }
        // Delay clearing to ensure the spinning ring is visible (minimum BUSY_HOLD_MS)
        _busyClearTimers[payload.agent_id] = setTimeout(function () {
            delete _busyClearTimers[payload.agent_id];
            avatar.setAttribute('data-busy', 'false');
        }, BUSY_HOLD_MS);
    }
}

function dispatchBusyChanged(payload) {
    document.dispatchEvent(new CustomEvent('evonic:agent-busy-changed', { detail: payload }));
}

function _onSidebarBusy(payload) {
    updateBusyAvatar(payload);
    if (payload && payload.busy) _promoteAgent(payload.agent_id);
}

function subscribeBusySSE() {
    if (typeof getSharedRealtime === 'undefined') {
        if (_busySSE) return;
        try {
            _busySSE = new EventSource('/api/agents/status/stream');
            _busySSE.addEventListener('agent_busy_changed', function (e) {
                try {
                    _onSidebarBusy(JSON.parse(e.data));
                } catch (_) {}
            });
            _busySSE.addEventListener('agent_turn_complete', function (e) {
                try {
                    _onTurnComplete(JSON.parse(e.data));
                } catch (_) {}
            });
            _busySSE.addEventListener('error', function () {
                _busySSE.close();
                _busySSE = null;
                resyncBusyState();
                if (_busyReconnectTimer) clearTimeout(_busyReconnectTimer);
                _busyReconnectTimer = setTimeout(function () {
                    _busyReconnectTimer = null;
                    subscribeBusySSE();
                }, 2000);
            });
        } catch (_) {
            _busySSE = null;
            // EventSource not supported — polling fallback already active
        }
        return;
    }

    var rt = getSharedRealtime();
    // Backward compat: pages that poll for window._evRealtime (e.g. agent_detail.html)
    window._evRealtime = rt;
    rt.on('status', 'agent_busy_changed', function (payload) {
        _onSidebarBusy(payload);
        dispatchBusyChanged(payload);
    });
    rt.on('status', 'agent_turn_complete', _onTurnComplete);
}

function resyncBusyState() {
    fetch('/api/agents/busy')
        .then(function (r) { return r.json(); })
        .then(function (data) {
            document.querySelectorAll('#agent-sidebar .agent-avatar').forEach(function (avatar) {
                var agentId = avatar.getAttribute('data-agent-id');
                var busy = !!(data.busy || {})[agentId];
                avatar.setAttribute('data-busy', busy ? 'true' : 'false');
                // The authoritative server snapshot wins: cancel any stale
                // hold-clear timer so it cannot flip a confirmed-busy avatar
                // back to idle (stale BUSY_HOLD_MS debounce race).
                if (busy && _busyClearTimers[agentId]) {
                    clearTimeout(_busyClearTimers[agentId]);
                    delete _busyClearTimers[agentId];
                }
            });
            document.dispatchEvent(new CustomEvent('evonic:agent-busy-resync', { detail: data.busy || {} }));
        })
        .catch(function () {});
}

/* ── Waiting for the user's input (ask_user) ──
   An agent blocked on ask_user spins a PINK ring instead of the yellow busy
   ring, so "needs my input" is distinguishable from "still working".
   State comes from the realtime `questions` channel (question_required /
   question_resolved). A question can also be asked while this tab is closed,
   and question_resolved carries no agent_id, so we keep a local
   question_id → agent_id map and reconcile with /api/ask_user/pending_agents
   on load, reconnect and tab re-focus. */
var _askByAgent = {};      // agent_id -> { question_id: true }
var _askByQuestion = {};   // question_id -> agent_id
var _askPending = {};      // agent_id -> true, buffered until the avatar renders
var _askChangedAt = {};    // agent_id -> ms of the last local change (resync race guard)
var _askSSE = null;
var _askReconnectTimer = null;
var _askBoundRt = null;

function _applyAskingAvatar(agentId, asking) {
    _askChangedAt[agentId] = Date.now();
    if (asking) _askPending[agentId] = true;
    else delete _askPending[agentId];
    var avatar = document.querySelector(
        '#agent-sidebar .agent-avatar[data-agent-id="' + CSS.escape(agentId) + '"]'
    );
    if (!avatar) return;  // not rendered yet — renderSidebar() re-applies _askPending
    if (asking) avatar.setAttribute('data-asking', 'true');
    else avatar.removeAttribute('data-asking');
}

function addPendingQuestion(payload) {
    if (!payload || !payload.agent_id) return;
    var agentId = payload.agent_id;
    var qid = payload.question_id;
    if (qid) {
        _askByQuestion[qid] = agentId;
        if (!_askByAgent[agentId]) _askByAgent[agentId] = {};
        _askByAgent[agentId][qid] = true;
    }
    _applyAskingAvatar(agentId, true);
}

function removePendingQuestion(payload) {
    var qid = payload && payload.question_id;
    if (!qid) return;
    var agentId = _askByQuestion[qid];
    if (!agentId) {
        // We never saw this question (e.g. asked before this tab connected),
        // so a ring may be stale — reconcile instead of guessing.
        resyncAskingState();
        return;
    }
    delete _askByQuestion[qid];
    var open = _askByAgent[agentId] || {};
    delete open[qid];
    if (Object.keys(open).length) {
        // Another question of this agent is still waiting.
        _askChangedAt[agentId] = Date.now();
        return;
    }
    delete _askByAgent[agentId];
    _applyAskingAvatar(agentId, false);
}

/** Reconcile the pink rings with the server (which agents are waiting now). */
function resyncAskingState() {
    var startedAt = Date.now();
    fetch('/api/ask_user/pending_agents', { credentials: 'same-origin' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (data) {
            if (!data) return;
            var agents = data.agents || {};
            Object.keys(agents).forEach(function (agentId) {
                var open = {};
                (agents[agentId] || []).forEach(function (qid) {
                    open[qid] = true;
                    _askByQuestion[qid] = agentId;
                });
                _askByAgent[agentId] = open;
                _applyAskingAvatar(agentId, true);
            });
            // Clear rings the server no longer knows about — unless a realtime
            // event changed that agent after this fetch started (stale response).
            function isStale(agentId) {
                if (Object.prototype.hasOwnProperty.call(agents, agentId)) return false;
                if ((_askChangedAt[agentId] || 0) > startedAt) return false;
                delete _askByAgent[agentId];
                return true;
            }
            Object.keys(_askPending).forEach(function (agentId) {
                if (isStale(agentId)) delete _askPending[agentId];
            });
            document.querySelectorAll('#agent-sidebar .agent-avatar[data-asking="true"]').forEach(function (avatar) {
                var agentId = avatar.getAttribute('data-agent-id');
                if (isStale(agentId)) _applyAskingAvatar(agentId, false);
            });
        })
        .catch(function () {});
}

function subscribeAskingSSE() {
    if (typeof getSharedRealtime !== 'undefined') {
        var rt = getSharedRealtime();
        if (_askBoundRt === rt) return;
        _askBoundRt = rt;
        rt.on('questions', 'question_required', addPendingQuestion);
        rt.on('questions', 'question_resolved', removePendingQuestion);
        return;
    }

    // Fallback when realtime.js is not loaded: dedicated stream for the channel
    // (the server replays pending questions as a snapshot on connect).
    if (_askSSE) return;
    try {
        _askSSE = new EventSource('/api/realtime/stream?channels=questions&snapshot=1');
        _askSSE.addEventListener('question_required', function (e) {
            try { addPendingQuestion(JSON.parse(e.data)); } catch (_) {}
        });
        _askSSE.addEventListener('question_resolved', function (e) {
            try { removePendingQuestion(JSON.parse(e.data)); } catch (_) {}
        });
        _askSSE.addEventListener('error', function () {
            if (_askSSE) {
                _askSSE.close();
                _askSSE = null;
            }
            resyncAskingState();
            if (!_askReconnectTimer) {
                _askReconnectTimer = setTimeout(function () {
                    _askReconnectTimer = null;
                    subscribeAskingSSE();
                }, 3000);
            }
        });
    } catch (_) {
        _askSSE = null;
    }
}

function closeAskingRealtime() {
    if (_askReconnectTimer) {
        clearTimeout(_askReconnectTimer);
        _askReconnectTimer = null;
    }
    if (_askSSE) {
        try {
            _askSSE.close();
        } catch (_) {}
        _askSSE = null;
    }
}

// A hidden tab pauses the shared stream; on return, re-check what is waiting.
document.addEventListener('visibilitychange', function () {
    if (!document.hidden) {
        resyncAskingState();
        subscribeAskingSSE();
    }
});

function closeBusyRealtime() {
    if (_busyReconnectTimer) {
        clearTimeout(_busyReconnectTimer);
        _busyReconnectTimer = null;
    }
    if (_busySSE) {
        try {
            _busySSE.close();
        } catch (_) {}
        _busySSE = null;
    }
}

// Close the fallback EventSource on navigation (no-ops on the shared-RT
// path, which manages its own lifecycle via getSharedRealtime's handler).
window.addEventListener('pagehide', closeBusyRealtime);
window.addEventListener('beforeunload', closeBusyRealtime);
window.addEventListener('pagehide', closeAskingRealtime);
window.addEventListener('beforeunload', closeAskingRealtime);
window.addEventListener('pageshow', function () {
    resyncBusyState();
    resyncAskingState();
    subscribeBusySSE();
    subscribeAskingSSE();
});

/** Toggle sidebar collapsed state */
function toggleSidebar() {
    var sidebar = document.getElementById('agent-sidebar');
    var burger = document.getElementById('sidebar-toggle-btn');
    if (!sidebar) return;

    var collapsed = sidebar.classList.toggle('collapsed');
    if (burger) {
        burger.classList.toggle('collapsed', collapsed);
    }
    try {
        localStorage.setItem('evonic-sidebar-collapsed', collapsed ? '1' : '0');
    } catch (_) {}
}

/** Apply saved sidebar state from localStorage */
function _applySidebarState() {
    var sidebar = document.getElementById('agent-sidebar');
    if (!sidebar) return;
    var burger = document.getElementById('sidebar-toggle-btn');

    // Desktop has no toggle button, so a collapsed state saved earlier must not hide the sidebar for good.
    if (window.innerWidth >= 1024) {
        sidebar.classList.remove('collapsed');
        if (burger) burger.classList.remove('collapsed');
        return;
    }

    var collapsed;
    try {
        var saved = localStorage.getItem('evonic-sidebar-collapsed');
        if (saved !== null) {
            collapsed = saved === '1';
        } else {
            // Default: collapsed on mobile, open on desktop
            collapsed = window.innerWidth <= 768;
        }
    } catch (_) {
        collapsed = window.innerWidth <= 768;
    }

    if (collapsed) {
        sidebar.classList.add('collapsed');
        if (burger) burger.classList.add('collapsed');
    }
}

// Crossing into desktop width re-opens the sidebar (there is no toggle to do it there)
window.addEventListener('resize', function () {
    if (window.innerWidth >= 1024) _applySidebarState();
});

// Update selected ring when browser navigates back/forward (soft-switch uses pushState)
window.addEventListener('popstate', _updateSelectedAvatar);

/** Initialize the sidebar */
function initSidebar() {
    var sidebar = document.getElementById('agent-sidebar');
    if (!sidebar) return;

    fetchSidebarAgents().then(function () {
        resyncBusyState();
        resyncAskingState();
    });
    subscribeBusySSE();
    subscribeAskingSSE();
}
