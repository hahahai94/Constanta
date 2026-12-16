(function() {
    // ===== Общие обработчики без inline-атрибутов (CSP, П-52) =====
    document.addEventListener('click', function(event) {
        var cancelReply = event.target.closest('[data-cancel-reply]');
        if (cancelReply && typeof window.cancelReply === 'function') {
            window.cancelReply();
        }

        var scrollTarget = event.target.closest('[data-scroll-to]');
        if (scrollTarget && typeof window.scrollToMessage === 'function') {
            window.scrollToMessage(scrollTarget.dataset.scrollTo);
        }

        var selectable = event.target.closest('[data-select-on-focus]');
        if (selectable && typeof selectable.select === 'function') {
            selectable.select();
        }

        var confirmTarget = event.target.closest('[data-confirm]');
        if (confirmTarget && !window.confirm(confirmTarget.dataset.confirm)) {
            event.preventDefault();
            event.stopImmediatePropagation();
        }
    });

    document.querySelectorAll('[data-hide-on-error]').forEach(function(image) {
        image.addEventListener('error', function() {
            image.hidden = true;
            var fallback = document.querySelector(image.dataset.fallback);
            if (fallback) {
                fallback.hidden = false;
                fallback.style.display = 'inline';
            }
        });
    });

    // ===== CSRF =====
    // Токен берётся из meta-тега в base.html: раньше он читался только из
    // скрытого поля формы, которого нет на страницах без форм, поэтому
    // heartbeat молча получал 403.
    function getCSRFToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        if (meta && meta.content) return meta.content;
        var el = document.querySelector('[name=csrfmiddlewaretoken]');
        return el ? el.value : '';
    }

    // ===== Онлайн-статус =====
    function heartbeat() {
        var token = getCSRFToken();
        if (!token) return;
        var url = (document.body && document.body.dataset.heartbeatUrl) || '/api/heartbeat/';
        fetch(url, {
            method: 'POST',
            headers: { 'X-CSRFToken': token }
        }).catch(function() {});
    }

    heartbeat();
    setInterval(heartbeat, 60000);

    // ===== Выдвижная панель на мобильных =====
    // Разметка есть только на страницах чатов, поэтому всё под проверками.
    var sidebar = document.getElementById('chat-sidebar') || document.querySelector('.sidebar');
    var sidebarOverlay = document.getElementById('sidebar-overlay');
    var sidebarToggle = document.getElementById('mobile-menu-btn');

    function setSidebar(open) {
        if (!sidebar) return;
        sidebar.classList.toggle('show', open);
        if (sidebarOverlay) sidebarOverlay.classList.toggle('show', open);
        if (sidebarToggle) sidebarToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    }

    var dialogPanel = document.getElementById('dialog-panel');
    var dialogToggle = document.getElementById('dialog-panel-btn');
    var dialogClose = document.getElementById('dialog-panel-close');
    var chatWrapper = document.querySelector('.chat-wrapper');
    var dialogWide = 1100;

    function dialogIsWide() {
        return window.innerWidth >= dialogWide;
    }

    function dialogIsOpen() {
        if (!dialogPanel || !chatWrapper) return false;
        if (dialogIsWide()) return !chatWrapper.classList.contains('dialog-panel-collapsed');
        return dialogPanel.classList.contains('show');
    }

    function setDialog(open, persist) {
        if (!dialogPanel || !chatWrapper) return;
        if (dialogIsWide()) {
            chatWrapper.classList.toggle('dialog-panel-collapsed', !open);
            dialogPanel.classList.remove('show');
        } else {
            dialogPanel.classList.toggle('show', open);
            if (open) setSidebar(false);
            var leftOpen = sidebar && sidebar.classList.contains('show');
            if (sidebarOverlay) sidebarOverlay.classList.toggle('show', open || leftOpen);
        }
        if (dialogToggle) dialogToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
        if (persist) {
            try { localStorage.setItem('constanta-dialog-panel', open ? 'open' : 'closed'); } catch (e) {}
        }
    }

    function storedDialog() {
        try { return localStorage.getItem('constanta-dialog-panel'); } catch (e) { return null; }
    }

    if (dialogPanel) {
        setDialog(dialogIsWide() && storedDialog() !== 'closed', false);
    }

    if (sidebarToggle) {
        sidebarToggle.addEventListener('click', function(event) {
            event.stopPropagation();
            var open = !sidebar.classList.contains('show');
            if (open && dialogPanel && !dialogIsWide()) setDialog(false, false);
            setSidebar(open);
        });
    }
    if (dialogToggle) {
        dialogToggle.addEventListener('click', function(event) {
            event.stopPropagation();
            setDialog(!dialogIsOpen(), true);
        });
    }
    if (dialogClose) {
        dialogClose.addEventListener('click', function() { setDialog(false, true); });
    }
    if (sidebarOverlay) {
        sidebarOverlay.addEventListener('click', function() {
            setSidebar(false);
            if (dialogPanel && dialogPanel.classList.contains('show')) setDialog(false, true);
        });
    }
    document.addEventListener('keydown', function(event) {
        if (event.key !== 'Escape') return;
        setSidebar(false);
        if (dialogPanel && dialogPanel.classList.contains('show')) setDialog(false, true);
    });
    // при переходе к широкому экрану выдвижные панели возвращаются на место
    window.addEventListener('resize', function() {
        if (window.innerWidth > 768) setSidebar(false);
        if (!dialogPanel) return;
        dialogPanel.classList.remove('show');
        if (sidebarOverlay && !(sidebar && sidebar.classList.contains('show'))) {
            sidebarOverlay.classList.remove('show');
        }
        setDialog(dialogIsWide() && storedDialog() !== 'closed', false);
    });

    // ===== Просмотр изображения в полный экран =====
    var viewer = document.getElementById('image-viewer');
    var viewerImg = document.getElementById('image-viewer-img');
    var viewerDownload = document.getElementById('image-viewer-download');

    function openImageViewer(src, download, name) {
        if (!viewer || !src) return;
        viewerImg.src = src;
        viewerImg.alt = name || '';
        viewerDownload.href = download || src;
        viewerDownload.setAttribute('download', name || '');
        viewer.hidden = false;
        document.body.style.overflow = 'hidden';
    }

    function closeImageViewer() {
        if (!viewer || viewer.hidden) return;
        viewer.hidden = true;
        viewerImg.src = '';
        document.body.style.overflow = '';
    }

    // Делегирование: изображения появляются и после отправки, и после опроса.
    document.addEventListener('click', function(event) {
        var trigger = event.target.closest('[data-image-viewer]');
        if (trigger) {
            event.preventDefault();
            openImageViewer(
                trigger.dataset.imageViewer,
                trigger.dataset.imageDownload,
                trigger.dataset.imageName
            );
            return;
        }
        if (event.target === viewer || event.target.id === 'image-viewer-close') {
            closeImageViewer();
        }
    });

    document.addEventListener('keydown', function(event) {
        if (event.key === 'Escape') closeImageViewer();
    });
})();
