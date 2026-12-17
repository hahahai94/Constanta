(function() {
const root = document.querySelector('[data-channel-id]');
if (!root) return;

const channelId = root.dataset.channelId;
const postsContainer = document.querySelector('.posts-container');

function loadMorePosts() {
    const btn = document.getElementById('load-more-btn');
    if (!btn || btn.disabled) return;
    btn.disabled = true;

    const page = btn.dataset.page;
    const url = new URL(window.location.href);
    url.searchParams.set('page', page);

    fetch(url.toString(), { headers: {'X-Requested-With': 'XMLHttpRequest'} })
        .then(r => r.json())
        .then(data => {
            postsContainer.insertAdjacentHTML('beforeend', data.html);
            if (data.has_next) {
                btn.dataset.page = data.page + 1;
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
        if (!postsContainer || !payload.message_id) return;
        const node = postsContainer.querySelector(
            '[data-message-id="' + payload.message_id + '"]');
        if (node) node.remove();
    }
}

function doPoll(force) {
    if (isPolling) {
        if (force) pendingForcedPoll = true;
        return;
    }
    if (!force && (document.hidden || (realtimeSocket && realtimeSocket.isConnected()))) return;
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
        })
        .catch(() => {})
        .finally(() => {
            isPolling = false;
            if (pendingForcedPoll) {
                pendingForcedPoll = false;
                doPoll(true);
            }
        });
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
    setInterval(doPoll, 1000);
    document.addEventListener('visibilitychange', function() {
        if (!document.hidden) doPoll();
    });
}

document.querySelectorAll('[data-channel-post-form]').forEach(form => {
    form.addEventListener('submit', function(e) {
        e.preventDefault();
        const formData = new FormData(this);
        fetch(this.action, { method: 'POST', body: formData, headers: { 'X-CSRFToken': formData.get('csrfmiddlewaretoken') } })
            .then(r => r.json())
            .then(data => {
                if (data.status === 'ok') {
                    this.querySelector('textarea').value = '';
                    this.querySelector('[type="file"]').value = '';
                    doPoll(true);
                } else {
                    alert(data.message);
                }
            });
    });
});
})();
