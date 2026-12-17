/* Логика личного чата.
 *
 * Раньше этот код лежал инлайновым <script> прямо в index.html — 270 строк,
 * которые не кешировались браузером. Django-тегов внутри нет, поэтому файл
 * статический. Общая часть вынесена в chat-messages.js.
 */
(function() {
    const container = document.getElementById('messages-container');
    if (!container) return;

    window.updateChatPreview = function(peerId, preview) {
        if (!peerId || !preview) return;
        const item = document.querySelector('.chat-item[data-chat-user="' + peerId + '"]');
        if (!item) return;
        const target = item.querySelector('.chat-item-preview, .chat-preview');
        if (target) target.textContent = preview;
    };

    const params = new URLSearchParams(window.location.search);
    const userId = params.get('user_id');
    const groupId = params.get('group_id');
    let param = '';
    if (userId) param = 'user_id=' + encodeURIComponent(userId);
    else if (groupId) param = 'group_id=' + encodeURIComponent(groupId);

    window.initChatMessages({
        pollStateName: 'pollState',
        wsPath: userId ? '/ws/chat/direct/' + encodeURIComponent(userId) + '/' : '',
        pollState: {
            cursor: window.latestCursor(),
            url: new URL(window.location.href),
            param: param
        },
        pollImmediately: true,
        onServerData: function(data) {
            window.updateChatPreview(data.peer_id, data.preview);
        }
    });
})();
