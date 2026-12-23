(function () {
    const body = document.body;
    if (!body) return;

    const pollUrl = body.dataset.notificationsPollUrl;
    const chatListUrl = body.dataset.chatListUrl;
    const activeConvKey = body.dataset.activeConversationKey || '';
    const notifBadge = document.getElementById('notification-badge');
    const chatBadge = document.getElementById('global-chat-badge');
    const groupBadge = document.getElementById('global-group-badge');
    const channelBadge = document.getElementById('global-channel-badge');
    const toastContainer = document.getElementById('notification-toasts');
    const chatListEl = document.getElementById('chat-list');

    if (!pollUrl) return;

    let since = new Date().toISOString();
    let polling = false;
    let pendingImmediatePoll = false;
    let lastSummary = '';
    const shownIds = new Set();

    function updateBadge(el, count, key) {
        const num = Number(count) || 0;
        const targets = [];
        if (el) targets.push(el);
        if (key) {
            document.querySelectorAll('[data-badge="' + key + '"]').forEach(function (node) {
                targets.push(node);
            });
        }
        targets.forEach(function (target) {
            if (num > 0) {
                target.textContent = num > 99 ? '99+' : String(num);
                target.classList.remove('d-none');
            } else {
                target.textContent = '';
                target.classList.add('d-none');
            }
        });
    }

    function escapeHtml(str) {
        const div = document.createElement('div');
        div.textContent = str == null ? '' : String(str);
        return div.innerHTML;
    }

    function isSafeLocalUrl(url) {
        return typeof url === 'string' && url.startsWith('/') && !url.startsWith('//') && !url.startsWith('/\\');
    }

    function showToast(event) {
        if (!toastContainer || !event) return;
        // Новое сообщение в том же чате обновляет ту же запись уведомления
        // (id тот же), но увеличивает счётчик — ключ учитывает и его.
        const toastKey = String(event.id) + ':' + String(event.unread_count || 0);
        if (shownIds.has(toastKey)) return;
        shownIds.add(toastKey);
        if (shownIds.size > 200) {
            const first = shownIds.values().next().value;
            shownIds.delete(first);
        }

        const toast = document.createElement('a');
        toast.href = isSafeLocalUrl(event.url) ? event.url : '/notifications/';
        toast.className = 'toast show notification-toast text-decoration-none mb-2';
        toast.setAttribute('role', 'alert');

        const countBadge = event.unread_count > 1
            ? `<span class="badge badge-accent rounded-pill ms-1">${escapeHtml(event.unread_count)}</span>`
            : '';

        const iconClass = (typeof event.icon === 'string' && /^fa-[a-z0-9-]+$/.test(event.icon))
            ? event.icon
            : 'fa-bell';

        toast.innerHTML = `
            <div class="toast-header">
                <strong class="me-auto text-truncate"><i class="fa-solid ${iconClass} me-1"></i>${escapeHtml(event.title || 'Уведомление')}${countBadge}</strong>
                <button type="button" class="btn-close ms-2" aria-label="Закрыть"></button>
            </div>
            <div class="toast-body small text-truncate">${escapeHtml(event.message || '')}</div>
        `;

        const closeBtn = toast.querySelector('.btn-close');
        if (closeBtn) {
            closeBtn.addEventListener('click', function (e) {
                e.preventDefault();
                e.stopPropagation();
                toast.remove();
            });
        }

        toastContainer.appendChild(toast);
        setTimeout(function () {
            if (toast.parentNode) toast.remove();
        }, 6000);
    }

    function refreshChatList() {
        if (!chatListEl || !chatListUrl) return;
        const url = new URL(chatListUrl, window.location.origin);
        const currentParams = new URLSearchParams(window.location.search);
        const activeUserId = currentParams.get('user_id');
        if (activeUserId) {
            url.searchParams.set('user_id', activeUserId);
        }

        fetch(url.toString(), {
            headers: { 'X-Requested-With': 'XMLHttpRequest' },
            credentials: 'same-origin'
        })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (data && Array.isArray(data.chats) &&
                        typeof window.renderChatList === 'function') {
                    window.renderChatList(chatListEl, data.chats);
                }
            })
            .catch(function () {});
    }

    function pollNotifications() {
        if (document.hidden) return;
        if (polling) {
            pendingImmediatePoll = true;
            return;
        }
        polling = true;

        const url = new URL(pollUrl, window.location.origin);
        if (since) url.searchParams.set('since', since);

        fetch(url.toString(), {
            headers: { 'X-Requested-With': 'XMLHttpRequest' },
            credentials: 'same-origin'
        })
            .then(function (r) {
                if (!r.ok) throw new Error('poll-failed');
                return r.json();
            })
            .then(function (data) {
                if (!data) return;
                failures = 0;
                if (data.cursor) since = data.cursor;
                updateBadge(notifBadge, data.unread_notifications_count, 'notification');
                updateBadge(chatBadge, data.unread_messages_count, 'chat');
                updateBadge(groupBadge, data.unread_groups_count, 'group');
                updateBadge(channelBadge, data.unread_channels_count, 'channel');

                const summaryKey = [
                    data.unread_messages_count || 0,
                    data.unread_groups_count || 0,
                    data.unread_channels_count || 0,
                    data.unread_notifications_count || 0,
                ].join(':');
                if (lastSummary && summaryKey !== lastSummary) {
                    refreshChatList();
                }
                lastSummary = summaryKey;

                const events = Array.isArray(data.events) ? data.events : [];
                let hasChatChanges = false;
                events.forEach(function (ev) {
                    if (ev.conversation_key && ev.conversation_key === activeConvKey) {
                        return;
                    }
                    showToast(ev);
                    if (ev.type === 'message' || ev.type === 'mention' ||
                            ev.type === 'group_add') {
                        hasChatChanges = true;
                    }
                });
                if (hasChatChanges) {
                    refreshChatList();
                }
            })
            .catch(function () {
                failures += 1;
            })
            .finally(function () {
                polling = false;
                if (pendingImmediatePoll) {
                    pendingImmediatePoll = false;
                    pollNotifications();
                } else {
                    schedulePoll();
                }
            });
    }

    // Редкий опрос в фоне экономит батарею; при ошибках интервал растёт,
    // а в скрытой вкладке опрос полностью останавливается.
    const POLL_INTERVAL_MS = 8000;
    const POLL_MAX_INTERVAL_MS = 60000;
    let failures = 0;
    let pollTimer = null;

    function nextPollDelay() {
        if (failures <= 0) return POLL_INTERVAL_MS;
        return Math.min(
            POLL_INTERVAL_MS * Math.pow(2, Math.min(failures, 4)),
            POLL_MAX_INTERVAL_MS
        );
    }

    function schedulePoll() {
        if (pollTimer) {
            clearTimeout(pollTimer);
            pollTimer = null;
        }
        if (document.hidden) return;
        pollTimer = setTimeout(function () {
            pollTimer = null;
            pollNotifications();
        }, nextPollDelay());
    }

    function refreshNow() {
        failures = 0;
        pendingImmediatePoll = false;
        refreshChatList();
        pollNotifications();
    }

    schedulePoll();
    document.addEventListener('visibilitychange', function () {
        if (document.hidden) {
            if (pollTimer) {
                clearTimeout(pollTimer);
                pollTimer = null;
            }
            return;
        }
        refreshNow();
    });
    window.addEventListener('pageshow', function (event) {
        // Возврат из bfcache восстанавливает старый DOM со старыми бейджами,
        // хотя сервер уже пометил чат прочитанным. Обновляем сразу.
        if (event.persisted) refreshNow();
    });
    window.addEventListener('online', function () {
        if (!document.hidden) refreshNow();
    });
})();
