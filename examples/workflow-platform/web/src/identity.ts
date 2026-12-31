export const ALL_PERMISSION_NAMES = ['edit', 'publish', 'run', 'approve'] as const;

export interface IdentitySelection {
  presetId: string;
  userId: string;
  rolesText: string;
  roles: string[];
  permissions: string[];
  headers: Record<string, string>;
}

export interface IdentityPresetOption {
  id: string;
  label: string;
  userId: string;
  rolesText: string;
}

const ROLE_PERMISSIONS_LOCAL: Record<string, string[]> = {
  viewer: [],
  editor: ['edit', 'run'],
  approver: ['run', 'approve'],
  publisher: ['edit', 'publish', 'run'],
  admin: [...ALL_PERMISSION_NAMES],
  finance_lead: ['run', 'approve'],
  dept_manager: ['run', 'approve'],
  general_manager: ['run', 'approve'],
};

export const IDENTITY_PRESETS: IdentityPresetOption[] = [
  { id: 'local', label: '本地默认（全权限）', userId: '', rolesText: '' },
  { id: 'finance_lead', label: '财务主管 finance_lead（user_finance_zhang）', userId: 'user_finance_zhang', rolesText: 'finance_lead' },
  { id: 'dept_manager', label: '部门经理 dept_manager（user_dept_li）', userId: 'user_dept_li', rolesText: 'dept_manager' },
  { id: 'general_manager', label: '总经理 general_manager（user_gm_chen）', userId: 'user_gm_chen', rolesText: 'general_manager' },
  { id: 'viewer', label: '只读查看者 viewer（无编辑权限）', userId: 'user_viewer', rolesText: 'viewer' },
  { id: 'editor', label: '编辑者 editor（可编辑/试运行，不可发布）', userId: 'user_editor', rolesText: 'editor' },
  { id: 'custom', label: '自定义身份…', userId: '', rolesText: '' },
];

function splitRoles(raw: string): string[] {
  return raw
    .split(',')
    .map((part) => part.trim().toLowerCase())
    .filter(Boolean);
}

function derivePermissions(roles: string[], hasExplicitUser: boolean, presetId: string): string[] {
  if (presetId === 'local' || (!roles.length && presetId === 'custom' && !hasExplicitUser)) {
    return [...ALL_PERMISSION_NAMES];
  }
  const merged = new Set<string>();
  for (const role of roles) {
    for (const perm of ROLE_PERMISSIONS_LOCAL[role] ?? []) {
      merged.add(perm);
    }
  }
  if (!roles.length && hasExplicitUser) {
    // Matches backend compatibility rule: X-User-Id without role headers keeps ALL_PERMISSIONS.
    return [...ALL_PERMISSION_NAMES];
  }
  return ALL_PERMISSION_NAMES.filter((p) => merged.has(p));
}

export function buildIdentitySelection(
  presetId: string,
  customUserId: string,
  customRolesText: string,
): IdentitySelection {
  const preset = IDENTITY_PRESETS.find((item) => item.id === presetId) ?? IDENTITY_PRESETS[0];
  const isCustom = preset.id === 'custom';
  const userId = (isCustom ? customUserId : preset.userId).trim();
  const rolesText = isCustom ? customRolesText : preset.rolesText;
  const roles = splitRoles(rolesText);

  if (preset.id === 'local') {
    // Local full-permission preset sends no identity headers so backend treats it as local default.
    return {
      presetId: preset.id,
      userId: 'local-user',
      rolesText: '',
      roles: ['finance_lead', 'dept_manager', 'general_manager'],
      permissions: [...ALL_PERMISSION_NAMES],
      headers: {},
    };
  }

  const headers: Record<string, string> = {};
  if (userId) {
    headers['X-User-Id'] = userId;
  }
  if (roles.length > 0) {
    headers['X-User-Role'] = roles.join(',');
  }
  const effectiveUser = userId || 'local-user';
  return {
    presetId: preset.id,
    userId: effectiveUser,
    rolesText,
    roles,
    permissions: derivePermissions(roles, Boolean(userId), preset.id),
    headers,
  };
}

type HeadersGetter = () => Record<string, string>;

let latestOuterGetter: HeadersGetter | null = null;
let platformIdentityHeaders: Record<string, string> | null = null;
let sharedAuthFetchSingleton: typeof fetch | null = null;

function buildAuthFetch(getHeaders: HeadersGetter): typeof fetch {
  return (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const extra = getHeaders();
    const hasExtra = Object.keys(extra).length > 0;
    if (!hasExtra && init === undefined) {
      return fetch(input);
    }
    const headers: Record<string, string> = {};
    if (init?.headers) {
      if (Array.isArray(init.headers)) {
        for (const [key, value] of init.headers) {
          headers[key] = value;
        }
      } else if (init.headers instanceof Headers) {
        init.headers.forEach((value, key) => {
          headers[key] = value;
        });
      } else {
        Object.assign(headers, init.headers);
      }
    }
    for (const [key, value] of Object.entries(extra)) {
      headers[key] = value;
    }
    return fetch(input, { ...init, headers });
  };
}

/** Build a `fetch` wrapper injecting the current identity headers into every request. */
export function createAuthFetch(getHeaders: HeadersGetter): typeof fetch {
  latestOuterGetter = getHeaders;
  return buildAuthFetch(getHeaders);
}

/** Register the platform shell's currently selected identity headers for shared consumers. */
export function registerSharedIdentityHeaders(headers: Record<string, string> | null): void {
  platformIdentityHeaders = headers;
}

function sharedHeaders(): Record<string, string> {
  if (platformIdentityHeaders) {
    return platformIdentityHeaders;
  }
  return latestOuterGetter ? latestOuterGetter() : {};
}

/** Return a stable shared `fetch` using platform shell or latest outer designer identity headers. */
export function getSharedAuthFetch(): typeof fetch {
  if (!sharedAuthFetchSingleton) {
    sharedAuthFetchSingleton = buildAuthFetch(sharedHeaders);
  }
  return sharedAuthFetchSingleton;
}
