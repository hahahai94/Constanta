(function() {
const root = document.querySelector('[data-channel-id]');
if (!root) return;

const channelId = root.dataset.channelId;
const postsContainer = document.querySelector('.posts-container');

function loadMorePosts() {
    const btn = document.getElementById('load-more-btn');
    if (!btn || btn.disabled) return;
    btn.disabled = true;

    const url = new URL(window.location.href);
    url.searchParams.delete('page');
    url.searchParams.set('before', btn.dataset.before || '');

    fetch(url.toString(), { headers: {'X-Requested-With': 'XMLHttpRequest'} })
        .then(r => r.json())
        .then(data => {
            if (window.appendUniqueMessages) {
                window.appendUniqueMessages(postsContainer, data.html);
            } else if (postsContainer) {
                postsContainer.insertAdjacentHTML('beforeend', data.html);
            }
            if (data.has_earlier && data.before) {
                btn.dataset.before = data.before;
                btn.disabled = false;
            } else {
                btn.remove();
            }
        })
        .catch(() => { btn.disabled = false; });
}

document.getElementById('load-more-btn')?.addEventListener('click', loadMorePosts);

const pollState = { cursor: window.latestCursor(), channelId: channelId };
let isPolling = false;
let pendingForcedPoll = false;
let realtimeSocket = null;

function appendRealtimePost(payload) {
    if (!payload) return;
    if (payload.type === 'message.created') {
        if (postsContainer && payload.html) {
            const empty = postsContainer.querySelector('p.text-muted');
            if (empty) empty.remove();
            if (window.appendUniqueMessages) {
                window.appendUniqueMessages(postsContainer, payload.html, 'afterbegin');
            } else {
                postsContainer.insertAdjacentHTML('afterbegin', payload.html);
            }
        }
        if (window.advanceCursor && payload.cursor) {
            window.advanceCursor(pollState, payload.cursor);
        }
    } else if (payload.type === 'message.deleted') {
        if (window.rememberDeletedMessage) {
            window.rememberDeletedMessage(payload.message_id);
        } else if (postsContainer && payload.message_id) {
            const node = postsContainer.querySelector(
                '[data-message-id="' + payload.message_id + '"]');
            if (node) node.remove();
        }
    }
}

const POLL_PAGE = 30;
const CATCHUP_PAGES = 20;
const CATCHUP_PAUSE_MS = 200;
const CATCHUP_RETRY_MS = 2000;
let catchupBudget = 0;
let catchupRetryTimer = null;
let catchupPauseTimer = null;

function scheduleCatchup(delay) {
    if (catchupRetryTimer) return;
    catchupRetryTimer = setTimeout(function() {
        catchupRetryTimer = null;
        if (!document.hidden) doPoll(true);
    }, delay);
}

function requestPoll(force) {
    return new Promise(function(resolve) {
        if (isPolling) {
            if (force) pendingForcedPoll = true;
            resolve(null);
            return;
        }
        if (document.hidden && force) pendingForcedPoll = true;
        if (!force && (document.hidden || (realtimeSocket && realtimeSocket.isConnected() && catchupBudget <= 0))) {
            resolve(null);
            return;
        }
        if (document.hidden) {
            resolve(null);
            return;
        }
        isPolling = true;
        const url = '/api/poll/?' + (pollState.cursor ? 'after=' + encodeURIComponent(pollState.cursor) + '&' : '') + 'channel_id=' + pollState.channelId;
        fetch(url, { headers: {'X-Requested-With': 'XMLHttpRequest'} })
            .then(r => {
                if (r.status === 429) return { rateLimited: true };
                if (!r.ok) return { failed: true };
                return r.json();
            })
            .then(data => {
                if (data && data.rateLimited) {
                    scheduleCatchup(CATCHUP_RETRY_MS);
                    return data;
                }
                if (data && data.failed) {
                    pollFailures += 1;
                    return null;
                }
                if (!data) {
                    pollFailures += 1;
                    return null;
                }
                pollFailures = 0;
                if (data && data.count > 0) {
                    if (postsContainer) {
                        const empty = postsContainer.querySelector('p.text-muted');
                        if (empty) empty.remove();
                    }
                    let html = data.html;
                    if (window.filterHtmlAfterCursor) {
                        html = window.filterHtmlAfterCursor(html, pollState.cursor);
                    }
                    if (html) {
                        if (window.appendUniqueMessages) {
                            window.appendUniqueMessages(
                                postsContainer, html, 'afterbegin');
                        } else if (postsContainer) {
                            postsContainer.insertAdjacentHTML('afterbegin', html);
                        }
                    }
                    window.advanceCursor(pollState, data.cursor);
                }
                if (data && data.count === POLL_PAGE) {
                    if (catchupBudget > 0) catchupBudget -= 1;
                    if (catchupBudget > 0) {
                        pendingForcedPoll = true;
                    } else {
                        scheduleCatchup(CATCHUP_RETRY_MS);
                    }
                } else if (!pendingForcedPoll) {
                    catchupBudget = 0;
                }
                return data;
            })
            .catch(() => { pollFailures += 1; return null; })
            .then(data => {
                isPolling = false;
                if (pendingForcedPoll && !document.hidden) {
                    pendingForcedPoll = false;
                    if (catchupPauseTimer) clearTimeout(catchupPauseTimer);
                    catchupPauseTimer = setTimeout(function() {
                        catchupPauseTimer = null;
                        requestPoll(true).then(() => resolve(data));
                    }, CATCHUP_PAUSE_MS);
                    return;
                }
                resolve(data);
            });
    });
}

function doPoll(force) {
    if (force) {
        catchupBudget = CATCHUP_PAGES;
        if (!document.hidden) pendingForcedPoll = false;
    }
    return requestPoll(!!force);
}

// Как и в чате: при живом WebSocket опрос редкий, без него чаще,
// а при ошибках сети интервал растёт, экономя батарею и лимиты.
const POLL_SOCKET_MS = 5000;
const POLL_FALLBACK_MS = 2000;
const POLL_MAX_RETRY_MS = 30000;
let pollFailures = 0;
let pollTimer = null;

function nextPollDelay() {
    const base = (realtimeSocket && realtimeSocket.isConnected())
        ? POLL_SOCKET_MS : POLL_FALLBACK_MS;
    if (pollFailures <= 0) return base;
    return Math.min(base * Math.pow(2, Math.min(pollFailures, 4)), POLL_MAX_RETRY_MS);
}

function schedulePoll() {
    if (pollTimer) {
        clearTimeout(pollTimer);
        pollTimer = null;
    }
    if (document.hidden) return;
    pollTimer = setTimeout(function() {
        pollTimer = null;
        if (document.hidden) return;
        doPoll(false).then(schedulePoll, schedulePoll);
    }, nextPollDelay());
}

if (channelId) {
    if (typeof window.createChatSocket === 'function') {
        realtimeSocket = window.createChatSocket({
            path: '/ws/chat/channel/' + encodeURIComponent(channelId) + '/',
            onOpen: function() {
                pollFailures = 0;
                schedulePoll();
                doPoll(true);
            },
            onClose: function() {
                schedulePoll();
                if (!document.hidden) doPoll();
            },
            onMessage: appendRealtimePost
        });
    }
    schedulePoll();
    document.addEventListener('visibilitychange', function() {
        if (document.hidden) {
            if (pollTimer) {
                clearTimeout(pollTimer);
                pollTimer = null;
            }
            return;
        }
        pollFailures = 0;
        doPoll(true);
        schedulePoll();
    });
    window.addEventListener('online', function() {
        pollFailures = 0;
        if (!document.hidden) doPoll(true);
    });
}

document.querySelectorAll('[data-channel-post-form]').forEach(form => {
    let sending = false;
    let pendingClientKey = '';
    form.addEventListener('submit', function(e) {
        e.preventDefault();
        if (sending) return;
        sending = true;
        let handedOff = false;
        try {
            const textarea = this.querySelector('textarea');
            const fileInput = this.querySelector('[type="file"]');
            const textContent = textarea ? textarea.value.trim() : '';
            const hasFile = fileInput && fileInput.files.length > 0;
            if (!textContent && !hasFile) {
                return;
            }
            const formData = new FormData(this);
            if (!pendingClientKey) {
                pendingClientKey = window.newClientRequestKey
                    ? window.newClientRequestKey()
                    : String(Date.now());
            }
            formData.set('client_key', pendingClientKey);
            const seen = new Set();
            if (postsContainer) {
                postsContainer.querySelectorAll('[data-message-id]').forEach(function(node) {
                    seen.add(node.dataset.messageId);
                });
            }
            const action = this.action;
            function clearComposer() {
                pendingClientKey = '';
                if (textarea) textarea.value = '';
                if (fileInput) fileInput.value = '';
            }
            function postOnce() {
                return fetch(action, {
                    method: 'POST',
                    body: formData,
                    headers: { 'X-CSRFToken': formData.get('csrfmiddlewaretoken') }
                }).then(r => r.json());
            }
            handedOff = true;
            postOnce()
                .then(data => {
                    if (data.status === 'ok') {
                        clearComposer();
                        doPoll(true);
                    } else {
                        pendingClientKey = '';
                        alert(data.message);
                    }
                })
                .catch(() => {
                    return postOnce().then(data => {
                        if (data.status === 'ok') {
                            clearComposer();
                            doPoll(true);
                            return;
                        }
                        throw new Error('retry-failed');
                    }).catch(() => {
                        return doPoll(true).then(() => {
                            let appeared = false;
                            if (postsContainer) {
                                postsContainer.querySelectorAll('[data-message-id]').forEach(function(node) {
                                    if (!seen.has(node.dataset.messageId)) appeared = true;
                                });
                            }
                            if (appeared) {
                                clearComposer();
                                return;
                            }
                            alert('Ошибка соединения');
                        });
                    });
                })
                .finally(() => { sending = false; });
        } finally {
            if (!handedOff) sending = false;
        }
    });
});
})();
