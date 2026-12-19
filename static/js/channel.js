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
const CATCHUP_PAGES = 5;
let catchupBudget = 0;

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
            .then(r => r.ok ? r.json() : null)
            .then(data => {
                if (data && data.count > 0) {
                    if (postsContainer) {
                        const empty = postsContainer.querySelector('p.text-muted');
                        if (empty) empty.remove();
                    }
                    if (window.appendUniqueMessages) {
                        window.appendUniqueMessages(
                            postsContainer, data.html, 'afterbegin');
                    } else {
                        postsContainer.insertAdjacentHTML('afterbegin', data.html);
                    }
                    window.advanceCursor(pollState, data.cursor);
                }
                if (data && data.count === POLL_PAGE && catchupBudget > 0) {
                    catchupBudget -= 1;
                    pendingForcedPoll = true;
                } else if (!pendingForcedPoll) {
                    catchupBudget = 0;
                }
                return data;
            })
            .catch(() => null)
            .then(data => {
                isPolling = false;
                if (pendingForcedPoll && !document.hidden) {
                    pendingForcedPoll = false;
                    requestPoll(true).then(() => resolve(data));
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

if (channelId) {
    if (typeof window.createChatSocket === 'function') {
        realtimeSocket = window.createChatSocket({
            path: '/ws/chat/channel/' + encodeURIComponent(channelId) + '/',
            onOpen: function() { doPoll(true); },
            onClose: function() { if (!document.hidden) doPoll(); },
            onMessage: appendRealtimePost
        });
    }
    setInterval(function() { doPoll(false); }, 1000);
    document.addEventListener('visibilitychange', function() {
        if (!document.hidden) doPoll();
    });
}

document.querySelectorAll('[data-channel-post-form]').forEach(form => {
    let sending = false;
    form.addEventListener('submit', function(e) {
        e.preventDefault();
        if (sending) return;
        sending = true;
        const formData = new FormData(this);
        const seen = new Set();
        if (postsContainer) {
            postsContainer.querySelectorAll('[data-message-id]').forEach(function(node) {
                seen.add(node.dataset.messageId);
            });
        }
        fetch(this.action, { method: 'POST', body: formData, headers: { 'X-CSRFToken': formData.get('csrfmiddlewaretoken') } })
            .then(r => r.json())
            .then(data => {
                if (data.status === 'ok') {
                    this.querySelector('textarea').value = '';
                    const fileInput = this.querySelector('[type="file"]');
                    if (fileInput) fileInput.value = '';
                    doPoll(true);
                } else {
                    alert(data.message);
                }
            })
            .catch(() => {
                return doPoll(true).then(() => {
                    let appeared = false;
                    if (postsContainer) {
                        postsContainer.querySelectorAll('[data-message-id]').forEach(function(node) {
                            if (!seen.has(node.dataset.messageId)) appeared = true;
                        });
                    }
                    if (appeared) {
                        form.querySelector('textarea').value = '';
                        const fileInput = form.querySelector('[type="file"]');
                        if (fileInput) fileInput.value = '';
                        return;
                    }
                    alert('Ошибка соединения');
                });
            })
            .finally(() => { sending = false; });
    });
});
})();
