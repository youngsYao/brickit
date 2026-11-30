import {
  getStudioAccount,
  fetchStudioSession,
  loginStudioAccount,
  registerStudioAccount,
  logoutStudioAccount,
  requestStudioPasswordReset,
  confirmStudioPasswordReset,
  memberAvatarSvg,
} from './account-state.js';

const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];

const SHOWCASE_ITEMS = Object.freeze([
  {
    id: 'songen-example',
    watermark: 'Xiamen.',
    title: '厦大 · 颂恩楼',
    serial: '/ 001',
    pieces: '115 颗积木',
    caption: '红瓦飞檐与芙蓉湖畔群楼，支持逐块回放搭建与自由改色。',
    image: './assets/songen-preview.png',
    alt: '厦大 · 颂恩楼积木模型，包含红色屋顶、浅色塔身与湖畔底座',
  },
  {
    id: 'xmu-gate-example',
    watermark: 'Archway.',
    title: '厦大校门 · AI 生成',
    serial: '/ 002',
    pieces: '246 颗真实零件',
    caption: '由四视角参考图自动建模，完整还原三开间拱门与高低错落屋脊。',
    image: './examples/generated-gate/thumbnail.jpg',
    alt: '厦大校门积木模型，包含金色琉璃瓦屋顶与三开间石柱入口',
  },
  {
    id: 'songen-generated-example',
    watermark: 'Tower.',
    title: '颂恩楼塔身 · AI 生成',
    serial: '/ 003',
    pieces: '589 颗真实零件',
    caption: '通过碰撞、悬空与连接校验的高精度主塔装配，可导出 LDraw 原文件。',
    image: './examples/generated-songen/thumbnail.jpg',
    alt: '颂恩楼塔身积木模型，589 颗真实零件构成的红瓦高层塔楼',
  },
]);

const ui = {
  mode: 'signin', // 'signin' | 'register' | 'recover' | 'reset-confirm'
  showcaseIndex: 0,
  passwordFocused: false,
  passwordVisible: false,
  lookOffset: 0,
  submitting: false,
  resetToken: '',
};

function renderAvatar() {
  const frame = $('#pass-avatar-frame');
  if (!frame) return;
  const visor = ui.passwordFocused && !ui.passwordVisible;
  frame.innerHTML = memberAvatarSvg({ visor, look: ui.lookOffset });
}

function renderHolderLine() {
  const holder = $('#pass-holder');
  const title = $('#pass-title');
  if (!holder || !title) return;
  const activeAccount = getStudioAccount();
  if (!$('#active-pass-view').hidden && activeAccount) {
    title.textContent = '工作室通行证已检录';
    holder.textContent = `持证创作者 · ${activeAccount.name}`;
    return;
  }
  if (ui.mode === 'reset-confirm') {
    title.textContent = '设置新通行证密码';
    holder.textContent = '通过重置链接验证身份';
    return;
  }
  if (ui.mode === 'recover') {
    title.textContent = '找回通行证密码';
    holder.textContent = '通过注册邮箱验证身份';
    return;
  }
  if (ui.mode === 'register') {
    title.textContent = '领取工作室通行证';
    const typedName = $('#register-name')?.value.trim();
    holder.textContent = typedName ? `新创作者 · ${typedName}` : '建立你的专属创作档案';
    return;
  }
  title.textContent = '登录积木工作室';
  const typedAccount = $('#login-account')?.value.trim();
  const display = typedAccount ? typedAccount.split('@')[0] : '';
  holder.textContent = display ? `欢迎回来 · ${display}` : '持证创作者 · 待检录';
}

function evaluatePasswordStrength(value) {
  if (!value) return { score: 0, text: '输入至少 8 位字符拼稳密码锁' };
  let score = 0;
  if (value.length >= 8) score += 2;
  else if (value.length >= 4) score += 1;
  if (/[A-Za-z]/.test(value) && /\d/.test(value)) score += 1;
  if (value.length >= 12 || /[^A-Za-z0-9]/.test(value)) score += 1;
  score = Math.min(4, score);
  if (value.length < 8) return { score: Math.min(1, score), text: `还差 ${8 - value.length} 位即可达到基础长度` };
  const labels = ['', '基础强度', '结构稳固', '咬合紧密', '十分稳固'];
  return { score, text: labels[score] || '结构稳固' };
}

function updateStrengthMeter(inputId = 'register-password', meterId = 'password-strength', labelId = 'password-strength-label') {
  const meter = $('#' + meterId);
  const label = $('#' + labelId);
  const input = $('#' + inputId);
  if (!meter || !label || !input) return;
  const { score, text } = evaluatePasswordStrength(input.value);
  meter.dataset.score = String(score);
  label.textContent = text;
}

function setStatus(id, message, type = '') {
  const node = $('#' + id);
  if (!node) return;
  node.textContent = message;
  if (type) node.dataset.type = type;
  else delete node.dataset.type;
}

function clearFieldValidity(form) {
  form.querySelectorAll('.pass-input').forEach(input => input.removeAttribute('aria-invalid'));
}

function switchMode(nextMode, { focusTab = false } = {}) {
  ui.mode = nextMode;
  const tabSignin = $('#tab-signin');
  const tabRegister = $('#tab-register');
  const tablist = $('#pass-tablist');
  const loginForm = $('#login-form');
  const registerForm = $('#register-form');
  const recoverForm = $('#recover-form');
  const resetConfirmForm = $('#reset-confirm-form');

  const isAuxiliary = nextMode === 'recover' || nextMode === 'reset-confirm';
  tablist.hidden = isAuxiliary;
  recoverForm.hidden = nextMode !== 'recover';
  resetConfirmForm.hidden = nextMode !== 'reset-confirm';
  loginForm.hidden = nextMode !== 'signin';
  registerForm.hidden = nextMode !== 'register';

  if (!isAuxiliary) {
    const isSignin = nextMode === 'signin';
    tabSignin.setAttribute('aria-selected', String(isSignin));
    tabSignin.tabIndex = isSignin ? 0 : -1;
    tabRegister.setAttribute('aria-selected', String(!isSignin));
    tabRegister.tabIndex = !isSignin ? 0 : -1;
    if (focusTab) (isSignin ? tabSignin : tabRegister).focus({ preventScroll: true });
  }

  setStatus('login-status', '');
  setStatus('register-status', '');
  setStatus('recover-status', '');
  setStatus('reset-confirm-status', '');
  renderHolderLine();
  renderAvatar();
}

function renderActiveAccountState() {
  const account = getStudioAccount();
  const activeView = $('#active-pass-view');
  const formsShell = $('#auth-forms-shell');
  const returnSpan = $('.login-return-link span');
  if (!account || ui.mode === 'reset-confirm') {
    activeView.hidden = true;
    formsShell.hidden = false;
    if (returnSpan) returnSpan.textContent = account ? '返回创作工作台' : '先看示例，稍后登录';
    renderHolderLine();
    renderAvatar();
    return;
  }
  $('#active-pass-name').textContent = account.name;
  $('#active-pass-email').textContent = account.email || '工作室通行证';
  if (returnSpan) returnSpan.textContent = '返回创作工作台';
  activeView.hidden = false;
  formsShell.hidden = true;
  renderHolderLine();
  renderAvatar();
}

let showcaseTimer = null;
function selectShowcase(index, { focus = false } = {}) {
  const safeIndex = ((index % SHOWCASE_ITEMS.length) + SHOWCASE_ITEMS.length) % SHOWCASE_ITEMS.length;
  ui.showcaseIndex = safeIndex;
  const item = SHOWCASE_ITEMS[safeIndex];
  const tabs = $$('.gallery-tabs [role="tab"]');
  tabs.forEach((tab, i) => {
    const active = i === safeIndex;
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
    if (active && focus) tab.focus({ preventScroll: true });
  });

  const stage = $('#showcase-stage');
  stage.setAttribute('aria-labelledby', `showcase-tab-${safeIndex}`);
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  const applyContent = () => {
    $('#showcase-watermark').textContent = item.watermark;
    const img = $('#showcase-image');
    img.src = item.image;
    img.alt = item.alt;
    $('#showcase-title').textContent = item.title;
    $('#showcase-serial').textContent = item.serial;
    $('#showcase-pieces').textContent = item.pieces;
    $('#showcase-caption').textContent = item.caption;
    $('#showcase-open-link').dataset.exampleId = item.id;
    stage.classList.remove('is-switching');
  };

  clearTimeout(showcaseTimer);
  if (reducedMotion) {
    applyContent();
  } else {
    stage.classList.add('is-switching');
    showcaseTimer = setTimeout(applyContent, 140);
  }
}

function syncPasswordVisibilityButtons() {
  const labels = {
    'login-password': '登录密码',
    'register-password': '设置密码',
    'reset-new-password': '新密码',
  };
  $$('[data-toggle-password]').forEach(btn => {
    const target = btn.dataset.togglePassword;
    const input = $('#' + target);
    if (!input) return;
    const shown = input.type === 'text';
    btn.textContent = shown ? '隐藏' : '显示';
    btn.setAttribute('aria-pressed', String(shown));
    btn.setAttribute('aria-label', `${shown ? '隐藏' : '显示'}${labels[target] || '密码'}`);
  });
}

function redirectToStudio(user, statusNodeId) {
  ui.passwordFocused = false;
  renderAvatar();
  renderHolderLine();
  setStatus(statusNodeId, `欢迎进入工作室，${user.name}。正在打开工作台…`, 'success');
  setTimeout(() => {
    window.location.href = './';
  }, 360);
}

function bindEvents() {
  // Gallery showcase tabs
  $$('.gallery-tabs [role="tab"]').forEach((tab, index, list) => {
    tab.addEventListener('click', () => selectShowcase(index));
    tab.addEventListener('keydown', event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === 'Home'
        ? 0
        : event.key === 'End'
          ? list.length - 1
          : (index + (event.key === 'ArrowRight' ? 1 : -1) + list.length) % list.length;
      selectShowcase(next, { focus: true });
    });
  });

  // Remember selected showcase example when jumping to studio
  $('#showcase-open-link')?.addEventListener('click', event => {
    const exampleId = event.currentTarget.dataset.exampleId;
    try {
      if (exampleId) localStorage.setItem('brickit-showcase-jump', exampleId);
    } catch {}
  });

  // Auth mode tabs
  $$('.pass-tabs [role="tab"]').forEach((tab, index, list) => {
    tab.addEventListener('click', () => switchMode(index === 0 ? 'signin' : 'register'));
    tab.addEventListener('keydown', event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? list.length - 1 : 1 - index;
      switchMode(next === 0 ? 'signin' : 'register', { focusTab: true });
    });
  });

  // Password show/hide toggles
  $$('[data-toggle-password]').forEach(btn => {
    btn.addEventListener('click', () => {
      const input = $('#' + btn.dataset.togglePassword);
      if (!input) return;
      input.type = input.type === 'password' ? 'text' : 'password';
      ui.passwordVisible = input.type === 'text';
      syncPasswordVisibilityButtons();
      renderAvatar();
      input.focus({ preventScroll: true });
    });
  });

  // Avatar interactive response to form inputs
  for (const selector of ['#login-account', '#register-name', '#register-email', '#recover-email']) {
    const input = $(selector);
    if (!input) continue;
    input.addEventListener('focus', () => {
      ui.passwordFocused = false;
      ui.lookOffset = Math.min(1.4, (input.value.length % 9) * 0.18 - 0.5);
      renderAvatar();
    });
    input.addEventListener('input', () => {
      input.removeAttribute('aria-invalid');
      ui.lookOffset = Math.max(-1.3, Math.min(1.3, (input.value.length % 11) * 0.24 - 1.1));
      renderHolderLine();
      renderAvatar();
    });
    input.addEventListener('blur', () => {
      ui.lookOffset = 0;
      renderAvatar();
    });
  }

  for (const selector of ['#login-password', '#register-password', '#reset-new-password']) {
    const input = $(selector);
    if (!input) continue;
    input.addEventListener('focus', () => {
      ui.passwordFocused = true;
      ui.passwordVisible = input.type === 'text';
      renderAvatar();
    });
    input.addEventListener('input', () => {
      input.removeAttribute('aria-invalid');
      if (selector === '#register-password') {
        updateStrengthMeter('register-password', 'password-strength', 'password-strength-label');
      } else if (selector === '#reset-new-password') {
        updateStrengthMeter('reset-new-password', 'reset-password-strength', 'reset-password-strength-label');
      }
    });
    input.addEventListener('blur', event => {
      const toggle = event.relatedTarget?.closest?.('[data-toggle-password]');
      if (toggle) return;
      ui.passwordFocused = false;
      renderAvatar();
    });
  }

  // Quick demo fill
  $('#demo-fill-btn')?.addEventListener('click', () => {
    const accountInput = $('#login-account');
    const passwordInput = $('#login-password');
    accountInput.value = 'builder@brick.it';
    passwordInput.value = 'brickstudio2026';
    clearFieldValidity($('#login-form'));
    renderHolderLine();
    setStatus('login-status', '已填入本地演示账号，点击下方按钮即可登录工作台。');
    $('#login-submit')?.focus({ preventScroll: true });
  });

  // Recover password sheet
  $('#open-recover-btn')?.addEventListener('click', () => {
    const typed = $('#login-account')?.value.trim() || '';
    if (typed.includes('@')) $('#recover-email').value = typed;
    switchMode('recover');
    $('#recover-email')?.focus({ preventScroll: true });
  });

  $('#close-recover-btn')?.addEventListener('click', () => {
    switchMode('signin', { focusTab: true });
  });

  $('#cancel-reset-confirm-btn')?.addEventListener('click', () => {
    ui.resetToken = '';
    switchMode('signin', { focusTab: true });
    renderActiveAccountState();
  });

  $('#recover-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    if (ui.submitting) return;
    const emailInput = $('#recover-email');
    const submitBtn = $('#recover-submit');
    clearFieldValidity(event.currentTarget);
    const email = emailInput.value.trim();
    if (!email || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      emailInput.setAttribute('aria-invalid', 'true');
      emailInput.focus();
      setStatus('recover-status', '请输入有效的联系邮箱地址。', 'error');
      return;
    }
    ui.submitting = true;
    if (submitBtn) submitBtn.disabled = true;
    setStatus('recover-status', '正在发送重置指引…');
    try {
      const result = await requestStudioPasswordReset({ email });
      setStatus('recover-status', result.message || '若该邮箱已注册通行证，重置指引已发送。', 'success');
    } catch (error) {
      setStatus('recover-status', error.message || '发送失败，请稍后重试。', 'error');
    } finally {
      ui.submitting = false;
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  // Reset password confirmation submit
  $('#reset-confirm-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    if (ui.submitting) return;
    const passwordInput = $('#reset-new-password');
    const submitBtn = $('#reset-confirm-submit');
    clearFieldValidity(event.currentTarget);
    const newPassword = passwordInput.value;
    if (!newPassword || newPassword.length < 8) {
      passwordInput.setAttribute('aria-invalid', 'true');
      passwordInput.focus();
      setStatus('reset-confirm-status', '请设置至少 8 位新通行证密码。', 'error');
      return;
    }
    ui.submitting = true;
    if (submitBtn) submitBtn.disabled = true;
    setStatus('reset-confirm-status', '正在更新通行证密码…');
    try {
      const user = await confirmStudioPasswordReset({ token: ui.resetToken, newPassword });
      ui.resetToken = '';
      redirectToStudio(user, 'reset-confirm-status');
    } catch (error) {
      setStatus('reset-confirm-status', error.message || '重置链接已失效，请重新申请。', 'error');
      ui.submitting = false;
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  // Sign-in submit
  $('#login-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    if (ui.submitting) return;
    clearFieldValidity(event.currentTarget);
    const accountInput = $('#login-account');
    const passwordInput = $('#login-password');
    const submitBtn = $('#login-submit');
    const account = accountInput.value.trim();
    const password = passwordInput.value;
    const remember = !!$('#login-remember')?.checked;

    if (!account) {
      accountInput.setAttribute('aria-invalid', 'true');
      accountInput.focus();
      setStatus('login-status', '请填写邮箱或创作者代号。', 'error');
      return;
    }
    if (!password) {
      passwordInput.setAttribute('aria-invalid', 'true');
      passwordInput.focus();
      setStatus('login-status', '请输入登录密码。', 'error');
      return;
    }

    ui.submitting = true;
    if (submitBtn) submitBtn.disabled = true;
    setStatus('login-status', '正在核验工作室通行证…');
    try {
      const user = await loginStudioAccount({ account, password, remember });
      redirectToStudio(user, 'login-status');
    } catch (error) {
      setStatus('login-status', error.message || '账号或密码不正确，请重试。', 'error');
      if (error.code === 'INVALID_CREDENTIALS') {
        passwordInput.setAttribute('aria-invalid', 'true');
        passwordInput.focus();
      }
      ui.submitting = false;
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  // Register submit
  $('#register-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    if (ui.submitting) return;
    clearFieldValidity(event.currentTarget);
    const nameInput = $('#register-name');
    const emailInput = $('#register-email');
    const passwordInput = $('#register-password');
    const submitBtn = $('#register-submit');
    const name = nameInput.value.trim();
    const email = emailInput.value.trim();
    const password = passwordInput.value;

    if (!name) {
      nameInput.setAttribute('aria-invalid', 'true');
      nameInput.focus();
      setStatus('register-status', '请填写你的创作者称呼。', 'error');
      return;
    }
    if (name.includes('@')) {
      nameInput.setAttribute('aria-invalid', 'true');
      nameInput.focus();
      setStatus('register-status', '创作者称呼不能包含 @ 符号。', 'error');
      return;
    }
    if (!email || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      emailInput.setAttribute('aria-invalid', 'true');
      emailInput.focus();
      setStatus('register-status', '请填写格式有效的联系邮箱。', 'error');
      return;
    }
    if (!password || password.length < 8) {
      passwordInput.setAttribute('aria-invalid', 'true');
      passwordInput.focus();
      setStatus('register-status', '请设置至少 8 位通行证密码。', 'error');
      return;
    }

    ui.submitting = true;
    if (submitBtn) submitBtn.disabled = true;
    setStatus('register-status', '正在创建工作室通行证…');
    try {
      const user = await registerStudioAccount({ name, email, password, remember: true });
      redirectToStudio(user, 'register-status');
    } catch (error) {
      setStatus('register-status', error.message || '创建通行证失败，请重试。', 'error');
      if (error.code === 'EMAIL_TAKEN') {
        emailInput.setAttribute('aria-invalid', 'true');
        emailInput.focus();
      } else if (error.code === 'NAME_TAKEN') {
        nameInput.setAttribute('aria-invalid', 'true');
        nameInput.focus();
      }
      ui.submitting = false;
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  // Switch / Sign out from active pass view
  $('#switch-account-btn')?.addEventListener('click', async event => {
    const btn = event.currentTarget;
    btn.disabled = true;
    try {
      await logoutStudioAccount();
      renderActiveAccountState();
      switchMode('signin');
      $('#login-account')?.focus({ preventScroll: true });
    } finally {
      btn.disabled = false;
    }
  });
}

async function init() {
  const url = new URL(window.location.href);
  const resetToken = url.searchParams.get('reset_token')?.trim() || '';
  if (resetToken) {
    ui.resetToken = resetToken;
    ui.mode = 'reset-confirm';
    url.searchParams.delete('reset_token');
    history.replaceState(null, '', url);
  } else if (url.searchParams.get('tab') === 'register') {
    ui.mode = 'register';
  }

  updateStrengthMeter('register-password', 'password-strength', 'password-strength-label');
  updateStrengthMeter('reset-new-password', 'reset-password-strength', 'reset-password-strength-label');
  syncPasswordVisibilityButtons();
  bindEvents();

  const session = await fetchStudioSession();
  const demoBtn = $('#demo-fill-btn');
  if (demoBtn) demoBtn.hidden = !session.demoAvailable;

  if (ui.mode === 'reset-confirm') {
    switchMode('reset-confirm');
    $('#reset-new-password')?.focus({ preventScroll: true });
  } else if (ui.mode === 'register') {
    switchMode('register');
  } else {
    renderAvatar();
    renderHolderLine();
  }
  renderActiveAccountState();
  document.body.dataset.ready = 'true';
}

init();
