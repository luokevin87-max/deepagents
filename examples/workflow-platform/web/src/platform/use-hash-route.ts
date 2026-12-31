import { useCallback, useEffect, useState } from 'react';

export type RouteName =
  | 'agents'
  | 'agent-detail'
  | 'chat'
  | 'orchestration'
  | 'tools-skills'
  | 'memory'
  | 'governance'
  | 'model-gateway';

export interface ParsedHashRoute {
  name: RouteName;
  agentId?: string;
  subTab?: string;
  canonicalPath: string;
}

const ORCHESTRATION_TABS = new Set(['delegation', 'flow', 'dynamic']);

function fallbackAgents(): ParsedHashRoute {
  return { name: 'agents', canonicalPath: '#/agents' };
}

function safeDecode(segment: string): string {
  try {
    return decodeURIComponent(segment);
  } catch {
    return segment;
  }
}

/** Parse a location hash into a canonical platform route; unknown hashes fall back to `#/agents`. */
export function parseHashRoute(hash: string): ParsedHashRoute {
  const raw = hash.startsWith('#') ? hash.slice(1) : hash;
  if (!raw || raw === '/' || !raw.startsWith('/')) {
    return fallbackAgents();
  }
  const parts = raw.slice(1).split('/').filter(Boolean);
  if (parts.length === 1 && parts[0] === 'agents') {
    return { name: 'agents', canonicalPath: '#/agents' };
  }
  if (parts.length === 2 && parts[0] === 'agents') {
    const agentId = safeDecode(parts[1]);
    if (agentId) {
      return { name: 'agent-detail', agentId, canonicalPath: `#/agents/${encodeURIComponent(agentId)}` };
    }
    return fallbackAgents();
  }
  if (parts.length === 1 && parts[0] === 'chat') {
    return { name: 'chat', canonicalPath: '#/chat' };
  }
  if (parts.length === 2 && parts[0] === 'chat') {
    const agentId = safeDecode(parts[1]);
    if (agentId) {
      return { name: 'chat', agentId, canonicalPath: `#/chat/${encodeURIComponent(agentId)}` };
    }
    return { name: 'chat', canonicalPath: '#/chat' };
  }
  if (parts[0] === 'orchestration' && parts.length <= 2) {
    const subTab = parts.length === 2 && ORCHESTRATION_TABS.has(parts[1]) ? parts[1] : 'delegation';
    return { name: 'orchestration', subTab, canonicalPath: `#/orchestration/${subTab}` };
  }
  if (parts.length === 1 && parts[0] === 'tools-skills') {
    return { name: 'tools-skills', canonicalPath: '#/tools-skills' };
  }
  if (parts.length === 1 && parts[0] === 'memory') {
    return { name: 'memory', canonicalPath: '#/memory' };
  }
  if (parts.length === 1 && parts[0] === 'governance') {
    return { name: 'governance', canonicalPath: '#/governance' };
  }
  if (parts.length === 1 && parts[0] === 'model-gateway') {
    return { name: 'model-gateway', canonicalPath: '#/model-gateway' };
  }
  return fallbackAgents();
}

/** Resolve `?demo=1` from `location.search` (before `#`), falling back to the given boolean. */
export function resolveSearchDemoPresets(search: string, fallback?: boolean): boolean {
  try {
    if (new URLSearchParams(search).get('demo') === '1') {
      return true;
    }
  } catch {
    // Ignore malformed search strings and use the fallback.
  }
  return Boolean(fallback);
}

function normalizeTargetHash(target: string): string {
  let path = target.trim();
  if (path.startsWith('#')) {
    path = path.slice(1);
  }
  path = path.replace(/^\/+/, '').replace(/\/+$/, '');
  return path ? `#/${path}` : '#/agents';
}

/** Hash-only SPA route hook; navigation preserves `window.location.search` (`?demo=1`). */
export function useHashRoute() {
  const [hash, setHash] = useState<string>(() => window.location.hash);

  useEffect(() => {
    const onHashChange = () => setHash(window.location.hash);
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  const navigate = useCallback((target: string) => {
    const nextHash = normalizeTargetHash(target);
    if (window.location.hash !== nextHash) {
      window.location.hash = nextHash;
    }
    setHash(nextHash);
  }, []);

  return { route: parseHashRoute(hash), navigate };
}
