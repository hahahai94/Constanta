(function() {
const root = document.getElementById('group-chat');
if (!root) return;

const groupId = root.dataset.groupId;
const urls = {
    setRole: root.dataset.setRoleUrl,
    removeMember: root.dataset.removeMemberUrl,
    updateGroup: root.dataset.updateGroupUrl,
    addMember: root.dataset.addMemberUrl
};

window.initChatMessages({
    pollStateName: 'pollGroupState',
    wsPath: '/ws/chat/group/' + encodeURIComponent(groupId) + '/',
    typingShowName: true,
    pollState: {
        cursor: window.latestCursor(),
        groupId: groupId,
        param: 'group_id=' + encodeURIComponent(groupId)
    }
});

// ===== УПРАВЛЕНИЕ =====
window.changeRole = (uid, role) => {
    const roleName = role === 'admin' ? 'администратором' : 'обычным участником';
    if (!confirm(`Сделать пользователя ${roleName}?`)) return;

    fetch(urls.setRole, {
        method: 'POST',
        headers: {
            'X-CSRFToken': window.chatGetCSRFToken(),
            'Content-Type': 'application/json'
        },
        body: JSON.stringify({ group_id: groupId, user_id: uid, role: role })
    })
    .then(r => r.json())
    .then(d => {
        if (d.status === 'ok') location.reload();
        else alert('Ошибка: ' + (d.error || d.message));
    });
};

window.removeMember = (uid) => {
    if (!confirm('Удалить участника из группы?')) return;
    fetch(urls.removeMember, {
        method: 'POST',
        headers: {
            'X-CSRFToken': window.chatGetCSRFToken(),
            'Content-Type': 'application/json'
        },
        body: JSON.stringify({ group_id: groupId, user_id: uid })
    })
    .then(r => r.json())
    .then(d => {
        if (d.status === 'ok') location.reload();
        else alert('Ошибка: ' + (d.error || d.message));
    });
};

window.saveGroupSettings = () => {
    const nameInput = document.getElementById('group-name-input');
    const descInput = document.getElementById('group-desc-input');
    const avatarInput = document.getElementById('avatar-upload');
    const name = nameInput ? nameInput.value.trim() : '';
    const desc = descInput ? descInput.value.trim() : '';
    const avatarFile = avatarInput && avatarInput.files[0];

    if (!name) {
        alert('Введите название группы');
        return;
    }

    const removeAvatar = document.getElementById('remove-group-avatar')?.checked;
    const formData = new FormData();
    formData.append('name', name);
    formData.append('description', desc);
    if (avatarFile) formData.append('avatar', avatarFile);
    else if (removeAvatar) formData.append('remove_avatar', 'true');

    fetch(urls.updateGroup, {
        method: 'POST',
        headers: { 'X-CSRFToken': window.chatGetCSRFToken() },
        body: formData
    })
    .then(r => r.json())
    .then(d => {
        if (d.status === 'ok') location.reload();
        else alert('Ошибка: ' + (d.error || d.message || 'Не удалось сохранить'));
    })
    .catch(err => {
        console.error(err);
        alert('Ошибка сохранения');
    });
};

document.getElementById('avatar-upload')?.addEventListener('change', function(e) {
    const file = e.target.files[0];
    const preview = document.getElementById('modal-avatar-preview');
    if (file && preview) {
        const reader = new FileReader();
        reader.onload = function(event) {
            preview.src = event.target.result;
        };
        reader.readAsDataURL(file);
    }
});

const addMemberSelect = document.getElementById('add-member-select');
const addMemberBtn = document.getElementById('add-member-btn');

if (addMemberSelect && addMemberBtn && addMemberSelect.options.length <= 1) {
    addMemberBtn.disabled = true;
}

addMemberBtn?.addEventListener('click', function() {
    const username = addMemberSelect?.value;
    if (!username) {
        alert('Выберите пользователя');
        return;
    }
    addMemberBtn.disabled = true;
    fetch(urls.addMember, {
        method: 'POST',
        headers: {
            'X-CSRFToken': window.chatGetCSRFToken(),
            'Content-Type': 'application/json'
        },
        body: JSON.stringify({ group_id: groupId, username: username })
    })
    .then(r => r.json())
    .then(d => {
        if (d.status === 'ok') {
            alert('Участник добавлен!');
            location.reload();
        } else {
            alert('Ошибка: ' + (d.message || d.error || 'Не удалось добавить'));
            addMemberBtn.disabled = false;
        }
    })
    .catch(() => {
        alert('Ошибка сети');
        addMemberBtn.disabled = false;
    });
});

document.querySelector('[data-save-group]')?.addEventListener('click', function() {
    window.saveGroupSettings();
});

document.querySelectorAll('[data-change-role]').forEach(function(button) {
    button.addEventListener('click', function() {
        window.changeRole(button.dataset.changeRole, button.dataset.role);
    });
});

document.querySelectorAll('[data-remove-member]').forEach(function(button) {
    button.addEventListener('click', function() {
        window.removeMember(button.dataset.removeMember);
    });
});

})();
