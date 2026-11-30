/** Studio authentication API client & isometric brick member badge artwork. */
const LEGACY_STORAGE_KEY = 'brickit-studio-account';

let currentUser = null;
let demoAvailable = true;

try {
  localStorage.removeItem(LEGACY_STORAGE_KEY);
} catch {}

export class AuthError extends Error {
  constructor(message, code = 'AUTH_FAILED', status = 0) {
    super(message);
    this.name = 'AuthError';
    this.code = code;
    this.status = status;
  }
}

async function authRequest(path, payload) {
  let response;
  try {
    response = await fetch('/api/auth/' + path, {
      method: payload === undefined ? 'GET' : 'POST',
      headers: {
        Accept: 'application/json',
        ...(payload === undefined ? {} : { 'Content-Type': 'application/json' }),
      },
      credentials: 'same-origin',
      cache: 'no-store',
      ...(payload === undefined ? {} : { body: JSON.stringify(payload) }),
    });
  } catch {
    throw new AuthError('暂时无法连接本地认证服务，请确认服务已启动后重试。', 'NETWORK_ERROR', 0);
  }
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const err = body?.error;
    throw new AuthError(
      err?.message || '操作暂时未能完成，请稍后重试。',
      err?.code || `HTTP_${response.status}`,
      response.status,
    );
  }
  if (!body || typeof body !== 'object') {
    throw new AuthError('服务端返回的数据无法识别。', 'INVALID_RESPONSE', response.status);
  }
  return body;
}

export function getStudioAccount() {
  return currentUser;
}

export function isDemoAvailable() {
  return demoAvailable;
}

export function setStudioAccount(user) {
  currentUser = user && typeof user === 'object' && user.name ? user : null;
  return currentUser;
}

export async function fetchStudioSession() {
  try {
    const data = await authRequest('me');
    demoAvailable = data.demoAvailable !== false;
    currentUser = data.authenticated && data.user ? data.user : null;
    return { authenticated: !!currentUser, user: currentUser, demoAvailable, offline: false };
  } catch {
    currentUser = null;
    return { authenticated: false, user: null, demoAvailable, offline: true };
  }
}

export async function loginStudioAccount({ account, password, remember = true }) {
  const data = await authRequest('login', { account, password, remember: !!remember });
  currentUser = data.user || null;
  return currentUser;
}

export async function registerStudioAccount({ name, email, password, remember = true }) {
  const data = await authRequest('register', { name, email, password, remember: !!remember });
  currentUser = data.user || null;
  return currentUser;
}

export async function logoutStudioAccount() {
  try {
    await authRequest('logout', {});
  } finally {
    currentUser = null;
  }
}

export async function requestStudioPasswordReset({ email }) {
  return authRequest('password-reset/request', { email });
}

export async function confirmStudioPasswordReset({ token, newPassword }) {
  const data = await authRequest('password-reset/confirm', { token, newPassword });
  currentUser = data.user || null;
  return currentUser;
}

/**
 * Isometric brick minifigure badge matching brick-user.svg's visual craft,
 * with subtle gaze and privacy visor motion.
 */
export function memberAvatarSvg({ visor = false, look = 0 } = {}) {
  const gazeX = Math.max(-1.6, Math.min(1.6, Number(look) || 0)).toFixed(2);
  const visorOffset = visor ? '0' : '-10';
  const visorOpacity = visor ? '1' : '0';
  return `<svg class="member-avatar-svg" viewBox="0 0 64 64" fill="none" aria-hidden="true" focusable="false">
    <ellipse cx="32" cy="58" rx="20" ry="4" fill="#3a4531" opacity=".1"/>
    <path d="m10 45 22-8 23 10v9l-23 7-22-9Z" fill="#829671" stroke="#708361" stroke-width="1.1" stroke-linejoin="round"/>
    <path d="m10 44 22-8 23 10-23 8Z" fill="#d2dcc0" stroke="#8fa37b" stroke-width="1" stroke-linejoin="round"/>
    <path d="m32 54 23-8v10l-23 7Z" fill="#a7b98f"/>
    <path d="M17 45v-8c0-6 6-10 14-10s15 4 15 10v9l-14 5Z" fill="#a9bd91" stroke="#7e956b" stroke-width="1.1" stroke-linejoin="round"/>
    <path d="M17 37c0-6 6-10 14-10s15 4 15 10l-14 5Z" fill="#cbd8b4" stroke="#8fa37b" stroke-width="1" stroke-linejoin="round"/>
    <path d="m32 42 14-5v9l-14 5Z" fill="#92aa7d"/>
    <path d="m27 30 5 2 5-2v5l-5 4-5-4Z" fill="#f6f3e5" stroke="#aab795" stroke-width=".8" stroke-linejoin="round"/>
    <path d="m31 35.5 3-.8v5.3l-2 2-2-2Z" fill="#cf765b"/>
    <path d="M22 14v10c0 6 20 6 20 0V14" fill="#d7d7b7" stroke="#9fa987" stroke-width="1"/>
    <path d="M32 14h10v10c0 3-5 5-10 5Z" fill="#c1c7a3"/>
    <ellipse cx="32" cy="14" rx="10" ry="5" fill="#f0eed8" stroke="#a8b18f" stroke-width="1"/>
    <path d="M28 7v5c0 2.5 8 2.5 8 0V7" fill="#c9d1ad" stroke="#9fae86" stroke-width=".85"/>
    <ellipse cx="32" cy="7" rx="4" ry="2" fill="#edf0d8" stroke="#a6b58e" stroke-width=".85"/>
    <g transform="translate(${gazeX} 0)">
      <path d="m25.5 19.2 2 .8m7.8 0 2-.8" stroke="#6c785b" stroke-width="1.5" stroke-linecap="round"/>
      <path d="M29 24.2c2 1.1 4.2 1.1 6.2-.2" stroke="#9b8262" stroke-width="1.05" stroke-linecap="round"/>
    </g>
    <g class="avatar-visor" style="transform:translateY(${visorOffset}px);opacity:${visorOpacity};transition:transform .2s cubic-bezier(.22,1,.36,1),opacity .18s cubic-bezier(.22,1,.36,1)">
      <path d="M20.5 16.5c4 2.4 19 2.4 23 0v5.2c-4 2.5-19 2.5-23 0Z" fill="#7c8f68" stroke="#5d6f4b" stroke-width=".9" stroke-linejoin="round"/>
      <path d="M23 18.2c3.5 1.2 9.5 1.4 13 .7" stroke="#fffdf6" stroke-opacity=".42" stroke-width="1" stroke-linecap="round"/>
    </g>
    <path d="m15 47 10 4m14 6 10-3" stroke="#e2e9cd" stroke-width="1" stroke-linecap="round"/>
  </svg>`;
}
