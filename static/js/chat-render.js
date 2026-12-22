/* Рендер сообщений, постов каналов и списка чатов из JSON.
 *
 * Раньше сервер присылал в JSON готовый HTML-фрагмент. Теперь API отдаёт
 * только данные, а разметка строится здесь через DOM API: пользовательский
 * текст попадает в textContent и не может исполниться как HTML.
 */
(function() {
    'use strict';

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function icon(classes) {
        const node = document.createElement('i');
        node.className = classes;
        return node;
    }

    const MENTION_RE = /@([\p{L}\p{N}_]+)/gu;

    function appendTextWithMentions(parent, text) {
        const value = text == null ? '' : String(text);
        const lines = value.split(/\r\n|\r|\n/);
        lines.forEach(function(line, index) {
            if (index > 0) parent.appendChild(document.createElement('br'));
            if (!line) return;
            let last = 0;
            let match;
            MENTION_RE.lastIndex = 0;
            while ((match = MENTION_RE.exec(line)) !== null) {
                if (match.index > last) {
                    parent.appendChild(document.createTextNode(line.slice(last, match.index)));
                }
                const mention = el('span', 'mention', match[0]);
                parent.appendChild(mention);
                last = match.index + match[0].length;
            }
            if (last < line.length) {
                parent.appendChild(document.createTextNode(line.slice(last)));
            }
        });
    }

    function truncateWords(value, limit) {
        const text = value == null ? '' : String(value).trim();
        if (!text) return '';
        const words = text.split(/\s+/);
        if (words.length <= limit) return words.join(' ');
        return words.slice(0, limit).join(' ') + '…';
    }

    function formatFileSize(bytes) {
        const size = Number(bytes) || 0;
        if (size <= 0) return '';
        if (size < 1024) {
            return size + '\u00a0' + (size === 1 ? 'байт' : 'байт');
        }
        const units = ['КБ', 'МБ', 'ГБ', 'ТБ'];
        let value = size / 1024;
        let unit = 0;
        while (value >= 1024 && unit < units.length - 1) {
            value /= 1024;
            unit += 1;
        }
        const rounded = value >= 10 ? Math.round(value) : Math.round(value * 10) / 10;
        return String(rounded) + '\u00a0' + units[unit];
    }

    function attachmentUrl(message, suffix) {
        if (!message.attachment) return '';
        return message.attachment.url + (suffix || '');
    }

    function buildReplyQuote(reply) {
        const quote = el('div', 'reply-quote');
        quote.dataset.scrollTo = reply.id;
        if (reply.is_deleted) {
            quote.appendChild(el('span', 'reply-quote-author reply-quote-deleted', 'Сообщение удалено'));
            quote.appendChild(el('span', 'reply-quote-text', '·'));
        } else {
            quote.appendChild(el(
                'span', 'reply-quote-author', reply.sender_username || 'Удалённый пользователь'));
            quote.appendChild(el('span', 'reply-quote-text', reply.preview || 'Вложение'));
        }
        return quote;
    }

    function buildMessageAttachment(message, bubble) {
        const attachment = message.attachment;
        if (!attachment || attachment.type === 'none') return;
        if (attachment.type === 'image') {
            const image = document.createElement('img');
            image.src = attachment.thumb_url;
            image.className = 'img-fluid rounded mb-2 chat-image message-image';
            image.alt = 'Изображение';
            image.loading = 'lazy';
            image.dataset.imageViewer = attachment.inline_url;
            image.dataset.imageDownload = attachment.download_url;
            image.dataset.imageName = attachment.original_name || 'image';
            bubble.appendChild(image);
        } else if (attachment.type === 'file') {
            const link = el('a', 'message-file');
            link.href = attachment.download_url;
            link.appendChild(icon('fa-solid fa-file me-1'));
            link.appendChild(document.createTextNode(
                (attachment.original_name || 'Файл') + ' '));
            const size = attachment.size ? formatFileSize(attachment.size) : '';
            if (size) {
                link.appendChild(el('small', '', size));
            }
            bubble.appendChild(link);
        } else if (attachment.type === 'voice') {
            const audio = document.createElement('audio');
            audio.controls = true;
            audio.className = 'w-100 mb-2';
            const source = document.createElement('source');
            source.src = attachment.inline_url;
            audio.appendChild(source);
            bubble.appendChild(audio);
        }
    }

    function buildChatMessage(message) {
        const isOwn = !!message.is_own;
        const wrapper = el(
            'div',
            'd-flex ' + (isOwn ? 'justify-content-end' : '') + ' mb-3'
        );
        wrapper.dataset.messageId = String(message.id);
        wrapper.dataset.cursor = message.cursor || '';

        let bubbleClass = 'message-bubble ' + (isOwn ? 'message-own' : 'message-other');
        if (message.is_mentioned) bubbleClass += ' mentioned';
        const bubble = el('div', bubbleClass);

        if (message.show_sender && !isOwn) {
            const sender = message.sender || {};
            bubble.appendChild(el(
                'div', 'message-sender',
                sender.display_name || sender.username || ''));
        }
        if (message.reply_to) {
            bubble.appendChild(buildReplyQuote(message.reply_to));
        }

        buildMessageAttachment(message, bubble);

        if (message.content) {
            const paragraph = el('p', 'mb-1 message-text');
            if (message.is_mentioned) {
                const badge = el('span', 'mention-badge');
                badge.title = 'Вас упомянули';
                badge.appendChild(icon('fa-solid fa-bell'));
                paragraph.appendChild(badge);
                paragraph.appendChild(document.createTextNode(' '));
            }
            appendTextWithMentions(paragraph, message.content);
            bubble.appendChild(paragraph);
        }

        const footer = el('div', 'message-footer');
        footer.appendChild(el('span', 'message-time', message.created_time || ''));
        const actions = el('span', 'message-actions');

        const sender = message.sender || {};
        const replyBtn = el('button', 'reply-btn');
        replyBtn.type = 'button';
        replyBtn.dataset.replyId = String(message.id);
        replyBtn.dataset.replyAuthor = sender.username || '';
        replyBtn.dataset.replyText = message.preview || 'Вложение';
        replyBtn.title = 'Ответить';
        replyBtn.setAttribute('aria-label', 'Ответить');
        replyBtn.appendChild(icon('fa-solid fa-reply'));
        actions.appendChild(replyBtn);

        if (message.can_delete || isOwn) {
            const deleteBtn = el('button', 'delete-btn');
            deleteBtn.type = 'button';
            deleteBtn.dataset.deleteId = String(message.id);
            deleteBtn.title = 'Удалить сообщение';
            deleteBtn.setAttribute('aria-label', 'Удалить сообщение');
            deleteBtn.appendChild(icon('fa-solid fa-trash'));
            actions.appendChild(deleteBtn);
        }

        footer.appendChild(actions);
        bubble.appendChild(footer);
        wrapper.appendChild(bubble);
        return wrapper;
    }

    function buildChannelPost(post) {
        const wrapper = el('div', 'post-card');
        wrapper.dataset.messageId = String(post.id);
        wrapper.dataset.cursor = post.cursor || '';

        const sender = post.sender || {};
        const meta = el('div', 'post-meta mb-2');
        meta.appendChild(el('strong', '', sender.username || ''));
        meta.appendChild(document.createTextNode(' \u2022 ' + (post.created_label || '')));
        wrapper.appendChild(meta);

        if (post.reply_to) {
            const reply = post.reply_to;
            const replyBox = el('div', 'reply-preview mb-2');
            const small = document.createElement('small');
            small.appendChild(document.createTextNode('Ответ на '));
            small.appendChild(el(
                'strong', '', reply.sender_username || 'Удалённый пользователь'));
            small.appendChild(document.createTextNode(
                ': ' + truncateWords(reply.content || '', 10)));
            replyBox.appendChild(small);
            wrapper.appendChild(replyBox);
        }

        const content = el('div', 'post-content');
        appendTextWithMentions(content, post.content || '');
        wrapper.appendChild(content);

        if (post.attachment && post.attachment.type !== 'none') {
            const box = el('div', 'mt-2');
            if (post.attachment.type === 'image') {
                const image = document.createElement('img');
                image.src = post.attachment.thumb_url;
                image.className = 'img-fluid rounded chat-image post-image';
                image.alt = 'Изображение';
                image.loading = 'lazy';
                image.dataset.imageViewer = post.attachment.inline_url;
                image.dataset.imageDownload = post.attachment.download_url;
                image.dataset.imageName = post.attachment.original_name || 'image';
                box.appendChild(image);
            } else {
                const link = el(
                    'a', 'btn btn-sm btn-outline-info rounded-pill');
                link.href = post.attachment.download_url;
                link.appendChild(icon('fa-solid fa-paperclip me-1'));
                link.appendChild(document.createTextNode(
                    post.attachment.name || post.attachment.original_name || 'Файл'));
                box.appendChild(link);
            }
            wrapper.appendChild(box);
        }
        return wrapper;
    }

    function buildMessageNode(message) {
        if (!message) return null;
        if (message.kind === 'channel') return buildChannelPost(message);
        return buildChatMessage(message);
    }

    function buildChatListItem(chat, activeChatId) {
        const user = chat.user || {};
        const link = el('a', 'chat-item' + (
            chat.is_active || String(activeChatId || '') === String(user.id)
                ? ' active' : ''));
        link.href = '?user_id=' + encodeURIComponent(user.id);
        link.dataset.chatUser = String(user.id);
        link.dataset.conversationKey = chat.conversation_key || ('direct:' + user.id);

        const avatar = document.createElement('img');
        avatar.src = user.avatar_url || '';
        avatar.className = 'chat-avatar';
        avatar.alt = '';
        link.appendChild(avatar);

        const info = el('div', 'chat-item-info');
        const header = el('div', 'd-flex justify-content-between align-items-center gap-2');
        header.appendChild(el(
            'h6', 'mb-1 text-truncate',
            user.display_name || user.username || ''));
        if (chat.unread_count) {
            const badge = el('span', 'badge chat-unread-badge', chat.unread_count);
            badge.dataset.unreadKey = 'direct:' + user.id;
            header.appendChild(badge);
        }
        info.appendChild(header);

        const preview = el('small', 'chat-item-preview d-block');
        preview.textContent = chat.preview
            ? truncateWords(chat.preview, 5)
            : 'Начните переписку...';
        info.appendChild(preview);
        link.appendChild(info);
        return link;
    }

    function buildEmptyChatList() {
        const empty = el('div', 'chat-empty');
        empty.appendChild(icon('fa-regular fa-comment-dots'));
        empty.appendChild(el('p', '', 'У вас пока нет чатов'));
        return empty;
    }

    window.renderMessageNode = buildMessageNode;

    window.renderChatList = function(container, chats) {
        if (!container) return;
        const items = Array.isArray(chats) ? chats : [];
        container.textContent = '';
        if (!items.length) {
            container.appendChild(buildEmptyChatList());
            return;
        }
        items.forEach(function(chat) {
            container.appendChild(buildChatListItem(chat));
        });
    };
})();
