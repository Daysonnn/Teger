// ==========================================
//  Teger Mini App — app.js v2
// ==========================================

const tg = window.Telegram.WebApp;
tg.expand();
tg.ready();

let currentUser = tg.initDataUnsafe?.user || { id: 0, first_name: 'Гость' };
const urlParams = new URLSearchParams(window.location.search);
const groupParam = urlParams.get('chat_id') || tg.initDataUnsafe?.start_param;
const chatId = /^-[0-9]{1,16}$/.test(groupParam) && Number.isSafeInteger(Number(groupParam))
  ? Number(groupParam) : null;
let botUsername = 'tegerrbot';
let canManageGroup = false;
let sessionExpired = false;
let rolesRequest = 0;
let rosterRequest = 0;
let allRolesCache = [];
let chatMembersCache = [];
let activeModalRole = null;
let selectedRoleEmoji = '🛡️';
let isOwnerUser = false;
let currentSendMode = 'single';
let activeTab = 'roles';

// ---- Init UI ----
document.getElementById('user-display-name').textContent = currentUser.first_name || 'Гость';
document.getElementById('chat-info').textContent = chatId
  ? `Чат ${chatId}`
  : currentUser.first_name || 'Гость';

if (chatId) document.getElementById('admin-chat-id').value = chatId;

const savedDraft = localStorage.getItem('teger_broadcast_draft');
if (savedDraft) document.getElementById('admin-msg-text').value = savedDraft;

// ---- Utils ----
function esc(t) {
  return (t || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

function haptic(type = 'light') {
  tg.HapticFeedback?.impactOccurred(type);
}

let _toastTimer;
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('visible');
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => el.classList.remove('visible'), 2800);
}

function saveDraftMessage() {
  localStorage.setItem('teger_broadcast_draft', document.getElementById('admin-msg-text').value);
}

function restoreLastMessage() {
  const s = localStorage.getItem('teger_broadcast_draft');
  if (s) { document.getElementById('admin-msg-text').value = s; haptic(); toast('Черновик восстановлен'); }
  else toast('Черновиков нет');
}

// ---- Animated counter ----
function animateCount(el, target) {
  const start = parseInt(el.textContent) || 0;
  if (start === target) { el.textContent = String(target); return; }
  const dur = 600, step = 16;
  let t = 0;
  const timer = setInterval(() => {
    t += step;
    const p = Math.min(t / dur, 1);
    const ease = 1 - Math.pow(1 - p, 3);
    el.textContent = Math.round(start + (target - start) * ease);
    if (p >= 1) clearInterval(timer);
  }, step);
}

// ---- Tab switching ----
function switchTab(name, btn) {
  haptic('light');
  activeTab = name;

  document.querySelectorAll('.tab-page').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));

  const page = document.getElementById(`tab-${name}`);
  if (page) page.classList.add('active');
  if (btn) btn.classList.add('active');
  else {
    const navBtn = document.querySelector(`.nav-btn[data-tab="${name}"]`);
    if (navBtn) navBtn.classList.add('active');
  }

  if (name === 'stats') fetchChatMembers();
  else if (name === 'logs') fetchAuditLogs();
  else if (name === 'achievements') fetchAchievements();
  else if (name === 'admin') fetchAdminStats();
}

// ---- Pull-to-refresh ----
let _pullStart = 0, _pulling = false, _refreshThreshold = 72;
const _container = document.querySelector('.page-container');
const _pullEl = document.getElementById('pull-indicator');

_container.addEventListener('touchstart', e => {
  if (_container.scrollTop === 0) _pullStart = e.touches[0].clientY;
}, { passive: true });

_container.addEventListener('touchmove', e => {
  if (!_pullStart) return;
  const dy = e.touches[0].clientY - _pullStart;
  if (dy > 20 && _container.scrollTop === 0) {
    _pulling = true;
    if (dy > _refreshThreshold) _pullEl.classList.add('visible');
  }
}, { passive: true });

_container.addEventListener('touchend', async () => {
  if (_pulling && _pullEl.classList.contains('visible')) {
    haptic('medium');
    await refreshCurrentTab();
    await new Promise(r => setTimeout(r, 400));
  }
  _pullEl.classList.remove('visible');
  _pulling = false;
  _pullStart = 0;
});

async function refreshCurrentTab() {
  if (activeTab === 'roles') await fetchRoles();
  else if (activeTab === 'stats') await fetchChatMembers();
  else if (activeTab === 'logs') await fetchAuditLogs();
  else if (activeTab === 'achievements') await fetchAchievements();
  else if (activeTab === 'admin') await fetchAdminStats();
}

// ---- API ----
async function apiFetch(url, options = {}) {
  const headers = Object.assign({}, options.headers);
  if (tg && tg.initData) {
    headers['X-Telegram-Init-Data'] = tg.initData;
  }
  const response = await fetch(url, { ...options, headers, cache: 'no-store' });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    if (response.status === 401) {
      showExpiredSession();
    } else if (response.status === 403) {
      setManagement(false);
      closeMemberModal();
    }
    throw new Error(data.error || 'Не удалось получить ответ от бота.');
  }
  return response;
}

function setManagement(allowed) {
  canManageGroup = allowed === true;
  document.querySelectorAll('[data-group-admin]').forEach(el => {
    el.style.display = canManageGroup ? '' : 'none';
  });
}

function showExpiredSession() {
  if (sessionExpired) return;
  sessionExpired = true;
  closeMemberModal();
  const notice = document.createElement('p');
  notice.className = 'loader-state';
  notice.setAttribute('role', 'alert');
  notice.textContent = 'Сессия истекла. Закройте Mini App и откройте её заново из Telegram.';
  document.querySelector('.bottom-nav').style.display = 'none';
  _container.querySelectorAll('.tab-page').forEach(el => { el.style.display = 'none'; });
  _container.prepend(notice);
}

async function apiPost(url, body) {
  const res = await apiFetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  });
  return res.json();
}

// ---- Owner check ----
async function checkOwnerStatus() {
  if (!currentUser.id) return;
  try {
    const res = await apiFetch('/api/admin/check');
    const data = await res.json();
    if (data.is_owner) {
      isOwnerUser = true;
      const btn = document.getElementById('admin-tab-btn');
      btn.style.display = 'flex';
    }
  } catch {}
}

// ---- Roles ----
function updateRoleSelectOptions(roles) {
  const sel = document.getElementById('add-member-role-select');
  if (!sel) return;
  const currentVal = sel.value;
  sel.innerHTML = '<option value="">Без роли (только в базу чата)</option>';
  roles.forEach(r => {
    const opt = document.createElement('option');
    opt.value = r.name;
    opt.textContent = `${r.emoji || '🛡️'} ${r.name}`;
    sel.appendChild(opt);
  });
  if (currentVal) sel.value = currentVal;
}

async function fetchRoles() {
  const container = document.getElementById('roles-list');
  if (!chatId) {
    container.innerHTML = `<div class="loader-state">Откройте Mini App из группы</div>`;
    return;
  }
  const requestId = ++rolesRequest;
  // Show skeletons
  container.innerHTML = `<div class="skeleton-card"></div><div class="skeleton-card"></div><div class="skeleton-card"></div>`;
  try {
    const res = await apiFetch(`/api/roles?chat_id=${chatId}`);
    const data = await res.json();
    if (sessionExpired || requestId !== rolesRequest) return;
    setManagement(data.can_manage);
    botUsername = data.bot_username || botUsername;
    allRolesCache = data.roles || [];

    animateCount(document.getElementById('stat-roles-count'), allRolesCache.length);

    filterRoles();
    updateRoleSelectOptions(allRolesCache);
  } catch (error) {
    if (sessionExpired || requestId !== rolesRequest) return;
    allRolesCache = [];
    setManagement(false);
    container.textContent = error.message || 'Ошибка соединения';
  }
}

function filterRoles() {
  const q = document.getElementById('search-input').value.toLowerCase().trim();
  renderRoles(allRolesCache.filter(r => r.name.toLowerCase().includes(q)));
}

function renderRoles(roles) {
  const container = document.getElementById('roles-list');
  container.innerHTML = '';

  if (!roles.length) {
    const emptyState = document.createElement('div');
    emptyState.className = 'loader-state';
    emptyState.textContent = 'В этой группе пока нет созданных ролей';
    container.appendChild(emptyState);
    return;
  }

  const frag = document.createDocumentFragment();
  roles.forEach((role, i) => {
    const isMember = role.members.some(m => m.user_id === currentUser.id);
    const icon = role.emoji || '🛡️';

    const card = document.createElement('div');
    card.className = 'role-card';
    card.style.animationDelay = `${i * 35}ms`;

    // 1. Верхняя панель карточки
    const topDiv = document.createElement('div');
    topDiv.className = 'role-card-top';

    const identityDiv = document.createElement('div');
    identityDiv.className = 'role-identity';

    const emojiDiv = document.createElement('div');
    emojiDiv.className = 'role-emoji';
    emojiDiv.textContent = icon;

    const nameDiv = document.createElement('div');
    nameDiv.className = 'role-name';
    nameDiv.textContent = role.name;

    identityDiv.appendChild(emojiDiv);
    identityDiv.appendChild(nameDiv);

    const countSpan = document.createElement('span');
    countSpan.className = 'role-count';
    countSpan.textContent = String(role.members.length);

    topDiv.appendChild(identityDiv);
    topDiv.appendChild(countSpan);
    card.appendChild(topDiv);

    // 2. Список участников роли
    const membersWrap = document.createElement('div');
    membersWrap.className = 'members-wrap';

    if (role.members && role.members.length > 0) {
      role.members.forEach(m => {
        const isMe = m.user_id === currentUser.id;
        const badge = document.createElement('span');
        badge.className = isMe ? 'mbadge me' : 'mbadge';
        badge.textContent = (isMe ? '⭐ ' : '') + (m.username || '');
        membersWrap.appendChild(badge);
      });
    } else {
      const noMembers = document.createElement('span');
      noMembers.className = 'no-members';
      noMembers.textContent = 'В этой роли пока нет участников';
      membersWrap.appendChild(noMembers);
    }
    card.appendChild(membersWrap);

    // 3. Панель действий роли
    const actionsDiv = document.createElement('div');
    actionsDiv.className = 'role-actions';

    const joinBtn = document.createElement('button');
    joinBtn.className = isMember ? 'btn-secondary grow' : 'btn-primary grow';
    joinBtn.textContent = isMember ? 'Выйти' : 'Вступить';
    joinBtn.addEventListener('click', () => {
      if (isMember) {
        leaveRole(role.name);
      } else {
        joinRole(role.name);
      }
    });
    actionsDiv.appendChild(joinBtn);

    const memberBtn = document.createElement('button');
    memberBtn.className = 'btn-icon';
    memberBtn.textContent = '👥';
    memberBtn.title = 'Участники';
    memberBtn.setAttribute('aria-label', `Участники роли ${role.name}`);
    memberBtn.addEventListener('click', () => openMemberModal(role.name));
    actionsDiv.appendChild(memberBtn);

    const shareBtn = document.createElement('button');
    shareBtn.className = 'btn-icon';
    shareBtn.textContent = '🔗';
    shareBtn.title = 'Скопировать ссылку';
    shareBtn.setAttribute('aria-label', `Скопировать ссылку на роль ${role.name}`);
    shareBtn.addEventListener('click', () => shareRoleLink(role));
    actionsDiv.appendChild(shareBtn);

    const deleteBtn = document.createElement('button');
    deleteBtn.className = 'btn-danger';
    deleteBtn.textContent = '🗑';
    deleteBtn.title = 'Удалить';
    deleteBtn.setAttribute('aria-label', `Удалить роль ${role.name}`);
    deleteBtn.addEventListener('click', () => deleteRole(role.name));
    deleteBtn.dataset.groupAdmin = '';
    if (canManageGroup) actionsDiv.appendChild(deleteBtn);

    card.appendChild(actionsDiv);
    frag.appendChild(card);
  });
  container.appendChild(frag);
}

// ---- Emoji select ----
function selectEmoji(el, emoji) {
  haptic('light');
  document.querySelectorAll('.emoji-btn').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  selectedRoleEmoji = emoji;
}

// ---- Create role ----
async function createNewRole() {
  const input = document.getElementById('new-role-input');
  const name = input.value.trim();
  if (!name) { toast('Введите название роли'); return; }
  haptic('medium');
  try {
    const data = await apiPost('/api/create', {
      chat_id: chatId, role_name: name, emoji: selectedRoleEmoji
    });
    if (data.status === 'success') {
      toast(`${selectedRoleEmoji} Роль «${name}» создана`);
      input.value = '';
      switchTab('roles', document.querySelector('.nav-btn[data-tab="roles"]'));
      fetchRoles();
    } else { toast('Роль с таким названием уже существует'); }
  } catch (error) { toast(error.message || 'Ошибка соединения'); }
}

// ---- Join / Leave ----
async function joinRole(name) {
  haptic('light');

  try {
    const data = await apiPost('/api/join', {
      chat_id: chatId, role_name: name
    });
    if (data.status === 'success') { toast(`Вы вступили в роль «${name}»`); fetchRoles(); }
    else if (data.status === 'already_in') toast('Вы уже состоите в этой роли');
    else toast('Не удалось вступить в роль');
  } catch (error) { toast(error.message || 'Ошибка соединения'); }
}

async function leaveRole(name) {
  haptic('light');
  try {
    const data = await apiPost('/api/leave', {
      chat_id: chatId, role_name: name
    });
    if (data.status === 'success') { toast(`Вы покинули роль «${name}»`); fetchRoles(); }
  } catch (error) { toast(error.message || 'Ошибка соединения'); }
}

async function shareRoleLink(role) {
  haptic('medium');
  const url = `https://t.me/${botUsername}?start=role_${role.id}_${chatId}`;
  try {
    await navigator.clipboard.writeText(url);
    toast(`Ссылка на роль «${role.name}» скопирована`);
  } catch {
    window.prompt('Скопируйте ссылку', url);
  }
}

async function deleteRole(name) {
  if (!confirm(`Удалить роль «${name}»?`)) return;
  haptic('medium');
  try {
    const data = await apiPost('/api/delete', { chat_id: chatId, role_name: name });
    if (data.status === 'success') { toast(`Роль «${name}» удалена`); fetchRoles(); }
  } catch (error) { toast(error.message || 'Ошибка соединения'); }
}

// ---- Chat members (Roster) ----
async function fetchChatMembers() {
  if (!chatId) return;
  const requestId = ++rosterRequest;
  try {
    const res = await apiFetch(`/api/chat_members?chat_id=${chatId}`);
    const data = await res.json();
    if (sessionExpired || requestId !== rosterRequest) return;
    setManagement(data.can_manage);
    chatMembersCache = data.members || [];
    animateCount(document.getElementById('stat-members-count'), chatMembersCache.length);
    renderRoster(chatMembersCache);
  } catch (error) {
    if (sessionExpired || requestId !== rosterRequest) return;
    chatMembersCache = [];
    document.getElementById('roster-list').textContent = error.message || 'Ошибка соединения';
  }
}

function renderRoster(members) {
  const el = document.getElementById('roster-list');
  el.innerHTML = '';
  if (!members.length) { el.innerHTML = `<div class="loader-state">Участников нет</div>`; return; }

  const frag = document.createDocumentFragment();
  members.forEach(m => {
    const row = document.createElement('div');
    row.className = 'list-item';
    const rolesTags = m.roles?.length
      ? m.roles.map(r => `<span style="font-size:11px;background:var(--surface-hover);border:1px solid var(--border);padding:2px 7px;border-radius:5px;margin-right:3px;">🛡️${esc(r)}</span>`).join('')
      : `<span style="font-size:11px;color:var(--text-3)">без ролей</span>`;
    row.innerHTML = `
      <div style="min-width:0;flex:1">
        <div class="list-item-main">👤 ${esc(m.username)}</div>
        <div style="margin-top:4px;display:flex;flex-wrap:wrap;gap:3px">${rolesTags}</div>
      </div>
    `;
    frag.appendChild(row);
  });
  el.appendChild(frag);
}

async function handleAddMemberManual() {
  const input = document.getElementById('add-member-input');
  const roleSelect = document.getElementById('add-member-role-select');
  if (!input) return;
  const rawUsernames = input.value.trim();
  if (!rawUsernames) {
    toast('Введите @username');
    return;
  }
  if (!chatId) {
    toast('Ошибка: нет ID чата');
    return;
  }

  const roleName = roleSelect ? roleSelect.value : '';
  haptic('light');

  try {
    const res = await apiPost('/api/chat_members/add', {
      chat_id: chatId,
      username: rawUsernames,
      role_name: roleName
    });

    if (res.status === 'success') {
      toast(`Добавлено участников: ${res.count}`);
      input.value = '';
      await fetchChatMembers();
      await fetchRoles();
    } else {
      toast(res.error || 'Ошибка при добавлении');
    }
  } catch (error) {
    toast(error.message || 'Ошибка соединения');
  }
}

async function syncAdminsFromWebApp() {
  if (!chatId) return;
  haptic('medium');
  toast('Синхронизация админов...');
  try {
    const data = await apiPost('/api/chat_members/sync', { chat_id: chatId });
    if (data.status === 'success') {
      toast(`Синхронизировано: ${data.synced} админов`);
      await fetchChatMembers();
      await fetchRoles();
    } else {
      toast(data.error || 'Ошибка синхронизации');
    }
  } catch (error) {
    toast(error.message || 'Ошибка соединения');
  }
}

// ---- Audit logs ----
async function fetchAuditLogs() {
  if (!chatId) return;
  try {
    const res = await apiFetch(`/api/audit_logs?chat_id=${chatId}`);
    const data = await res.json();
    renderLogs(data.logs || []);
  } catch {}
}

function renderLogs(logs) {
  const el = document.getElementById('logs-list');
  el.innerHTML = '';
  if (!logs.length) { el.innerHTML = `<div class="loader-state">История пуста</div>`; return; }

  const frag = document.createDocumentFragment();
  logs.forEach(l => {
    const row = document.createElement('div');
    row.className = 'list-item';
    row.innerHTML = `
      <div style="min-width:0;flex:1">
        <div class="list-item-main">${esc(l.username)} → ${esc(l.action)}</div>
        ${l.details ? `<div class="list-item-sub">${esc(l.details)}</div>` : ''}
      </div>
      <div class="list-item-side">${esc(l.time)}</div>
    `;
    frag.appendChild(row);
  });
  el.appendChild(frag);
}

// ---- Achievements ----
const ACH_ICONS = { first_join:'🛡️', multiclass:'🎭', party_starter:'🎉', party_hero:'⚡', sheriff:'👑', night_shift:'🌙', role_master:'🔥' };

// Track previously shown achievements
const _shownAchs = new Set(JSON.parse(localStorage.getItem('teger_shown_achs') || '[]'));

async function fetchAchievements() {
  // Works with or without chatId
  if (!currentUser.id) return;
  try {
    const url = chatId ? `/api/achievements?chat_id=${chatId}` : '/api/achievements';
    const res = await apiFetch(url);
    const data = await res.json();
    const achs = data.achievements || [];

    // Check for newly unlocked achievements to show in-app notification
    const newlyUnlocked = achs.filter(a => a.unlocked && !_shownAchs.has(a.id));
    for (const a of newlyUnlocked) {
      _shownAchs.add(a.id);
      showAchievementPopup(a);
    }
    localStorage.setItem('teger_shown_achs', JSON.stringify([..._shownAchs]));

    renderAchievements(achs);
  } catch(e) {
    console.error('achievements error', e);
    document.getElementById('achievements-list').innerHTML = `<div class="loader-state">Ошибка загрузки</div>`;
  }
}

function showAchievementPopup(ach) {
  const icon = ACH_ICONS[ach.id] || '🏆';
  haptic('medium');
  const el = document.getElementById('toast');
  el.innerHTML = `${icon} <b>Достижение разблокировано!</b> ${ach.title}`;
  el.classList.add('visible');
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => el.classList.remove('visible'), 4000);
}

function renderAchievements(achs) {
  const el = document.getElementById('achievements-list');
  el.innerHTML = '';
  if (!achs.length) { el.innerHTML = `<div class="loader-state">Ачивок пока нет</div>`; return; }

  const frag = document.createDocumentFragment();
  achs.forEach(a => {
    const div = document.createElement('div');
    div.className = `ach-item${a.unlocked ? ' unlocked' : ''}`;
    const icon = ACH_ICONS[a.id] || '🏆';
    div.innerHTML = `
      <div class="ach-icon">${icon}</div>
      <div class="ach-body">
        <div class="ach-name">${esc(a.title)}</div>
        <div class="ach-desc">${esc(a.desc)}</div>
      </div>
      <div class="ach-badge">${a.unlocked ? '✅' : '🔒'}</div>
    `;
    frag.appendChild(div);
  });
  el.appendChild(frag);
}

// ---- Admin ----
async function fetchAdminStats() {
  if (!isOwnerUser) return;
  try {
    const res = await apiFetch('/api/admin/stats');
    const data = await res.json();
    if (data.stats) {
      animateCount(document.getElementById('admin-stat-chats'), data.stats.chats);
      animateCount(document.getElementById('admin-stat-roles'), data.stats.roles);
      animateCount(document.getElementById('admin-stat-users'), data.stats.users);
      animateCount(document.getElementById('admin-stat-logs'), data.stats.logs);
    }
  } catch {}
}

function setSendMode(mode) {
  currentSendMode = mode;
  haptic('light');
  document.getElementById('toggle-single').classList.toggle('active', mode === 'single');
  document.getElementById('toggle-global').classList.toggle('active', mode === 'global');
  document.getElementById('chat-id-group').style.display = mode === 'global' ? 'none' : 'block';
  document.getElementById('admin-send-btn').textContent =
    mode === 'global' ? 'Разослать во все чаты' : 'Отправить в чат';
}

async function sendAdminMessage() {
  const chatTarget = document.getElementById('admin-chat-id').value.trim();
  const text = document.getElementById('admin-msg-text').value.trim();
  if (!text) { toast('Введите текст'); return; }
  if (currentSendMode === 'single' && !chatTarget) { toast('Укажите Chat ID'); return; }
  const isGlobal = currentSendMode === 'global';
  if (isGlobal && !confirm('Разослать сообщение во все чаты?')) return;

  const btn = document.getElementById('admin-send-btn');
  btn.disabled = true; btn.textContent = 'Отправка...';

  try {
    const data = await apiPost('/api/admin/send', {
      chat_id: chatTarget, message: text, is_global: isGlobal
    });
    if (data.status === 'success') {
      haptic('medium'); toast(data.message || 'Сообщение отправлено'); saveDraftMessage();
    } else toast(data.message || data.error || 'Ошибка отправки');
  } catch (error) { toast(error.message || 'Ошибка соединения'); }
  finally {
    btn.disabled = false;
    btn.textContent = isGlobal ? 'Разослать во все чаты' : 'Отправить в чат';
  }
}

// ---- Member modal ----
async function openMemberModal(roleName) {
  activeModalRole = roleName;
  haptic('medium');
  document.getElementById('modal-title').textContent = roleName;
  document.getElementById('manual-user-input').value = '';
  document.getElementById('modal-search').value = '';
  document.getElementById('modal-backdrop').classList.add('open');
  document.getElementById('modal-members-list').textContent = 'Обновляю список...';
  document.getElementById('modal-aliases-container').style.display = 'none';
  await fetchChatMembers();
  if (roleName !== activeModalRole || sessionExpired) return;
  renderModalMembers(chatMembersCache);

  // Алиасы
  if (canManageGroup && chatId) {
    document.getElementById('modal-aliases-container').style.display = 'block';
    await loadAliases(roleName);
  } else {
    document.getElementById('modal-aliases-container').style.display = 'none';
  }
}

async function loadAliases(roleName) {
  try {
    const res = await apiFetch(`/api/aliases?chat_id=${chatId}&role_name=${encodeURIComponent(roleName)}`);
    const data = await res.json();
    if (activeModalRole === roleName && !sessionExpired) renderAliases(data.aliases || []);
  } catch (e) {
    console.error(e);
  }
}

function renderAliases(aliases) {
  const container = document.getElementById('modal-aliases-list');
  container.innerHTML = '';
  aliases.forEach(a => {
    const badge = document.createElement('span');
    badge.className = 'mbadge me'; // используем стиль бейджа
    badge.style.cursor = 'pointer';
    badge.textContent = a + ' ✖';
    badge.onclick = () => deleteAlias(a);
    container.appendChild(badge);
  });
  if (aliases.length === 0) {
    container.innerHTML = '<span style="color:var(--text-secondary);font-size:12px;">Нет алиасов</span>';
  }
}

async function addAlias() {
  const inp = document.getElementById('manual-alias-input');
  const aliasName = inp.value.trim();
  if (!aliasName || !activeModalRole) return;

  try {
    const data = await apiPost('/api/aliases', {
      chat_id: chatId, role_name: activeModalRole, alias_name: aliasName
    });
    if (data.status === 'success') {
      toast('Алиас добавлен');
      inp.value = '';
      await loadAliases(activeModalRole);
    } else {
      toast('Ошибка или алиас существует');
    }
  } catch (error) { toast(error.message || 'Не удалось выполнить действие'); }
}

async function deleteAlias(aliasName) {
  if (!confirm(`Удалить алиас "${aliasName}"?`)) return;
  try {
    const data = await apiPost('/api/delete_alias', {
      chat_id: chatId, alias_name: aliasName
    });
    if (data.status === 'success') {
      toast('Алиас удален');
      await loadAliases(activeModalRole);
    } else {
      toast('Ошибка удаления');
    }
  } catch (error) { toast(error.message || 'Не удалось выполнить действие'); }
}

function closeMemberModal(event) {
  if (event && event.target !== document.getElementById('modal-backdrop')) return;
  document.getElementById('modal-backdrop').classList.remove('open');
  activeModalRole = null;
}

function filterModalMembers() {
  const q = document.getElementById('modal-search').value.toLowerCase().trim();
  renderModalMembers(chatMembersCache.filter(m => m.username.toLowerCase().includes(q)));
}

function renderModalMembers(members) {
  const el = document.getElementById('modal-members-list');
  el.innerHTML = '';
  if (!members.length) { el.innerHTML = `<div class="loader-state">Список пуст</div>`; return; }

  const role = allRolesCache.find(r => r.name === activeModalRole);
  const memberIds = new Set((role?.members || []).map(m => m.user_id));

  const frag = document.createDocumentFragment();
  members.forEach(m => {
    const inRole = memberIds.has(m.user_id);

    const row = document.createElement('div');
    row.className = 'modal-member-row';

    const nameEl = document.createElement('div');
    nameEl.className = 'modal-member-name';
    nameEl.textContent = `👤 ${m.username}`;

    const btn = document.createElement('button');
    if (inRole) {
      btn.className = 'btn-secondary';
      btn.style.cssText = 'min-height:36px;padding:0 12px;font-size:12px;';
      btn.textContent = '✅ В роли';
      btn.onclick = () => toggleMember(activeModalRole, m.user_id, m.username, false);
    } else {
      btn.className = 'btn-primary';
      btn.style.cssText = 'min-height:36px;padding:0 12px;font-size:12px;';
      btn.textContent = '+ Добавить';
      btn.onclick = () => toggleMember(activeModalRole, m.user_id, m.username, true);
    }

    row.appendChild(nameEl);
    if (canManageGroup) row.appendChild(btn);
    else if (inRole) row.append('В роли');
    frag.appendChild(row);
  });
  el.appendChild(frag);
}

let editingMembership = false;
async function editMember(roleName, url, fields, successLabel) {
  if (!roleName || !canManageGroup || editingMembership) return;
  editingMembership = true;
  try {
    const data = await apiPost(url, { chat_id: chatId, role_name: roleName, ...fields });
    if (data.status === 'success') {
      toast(data.count === 0 ? 'Участник уже в роли' : successLabel);
    } else if (data.status === 'already_in') {
      toast('Участник уже в роли');
    } else if (data.status === 'not_in') {
      toast('Участник уже вышел из роли');
    } else {
      toast('Не удалось изменить состав');
      return;
    }
    await Promise.all([fetchRoles(), fetchChatMembers()]);
    if (!sessionExpired && activeModalRole === roleName) {
      document.getElementById('manual-user-input').value = '';
      filterModalMembers();
    }
  } catch (error) {
    toast(error.message || 'Не удалось изменить состав');
  } finally {
    editingMembership = false;
  }
}

async function toggleMember(roleName, userId, username, add) {
  haptic('light');
  return editMember(roleName, '/api/roles/member', {
    user_id: userId, action: add ? 'add' : 'remove'
  }, add ? `${username} добавлен` : `${username} удалён`);
}

async function addManualUser() {
  const value = document.getElementById('manual-user-input').value.trim();
  if (!value) return;
  return editMember(activeModalRole, '/api/chat_members/add', { username: value }, 'Состав обновлён');
}

// ---- PC scroll for emoji ----
document.querySelectorAll('.emoji-row').forEach(el => {
  el.addEventListener('wheel', e => {
    if (e.deltaY) { e.preventDefault(); el.scrollLeft += e.deltaY; }
  }, { passive: false });
});



// ---- Boot ----
setManagement(false);
checkOwnerStatus();
fetchRoles();
// Проверяем новые ачивки в фоне при старте (для уведомлений в Mini App)
setTimeout(() => fetchAchievements(), 1500);
