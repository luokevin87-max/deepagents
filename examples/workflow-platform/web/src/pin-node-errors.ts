/** Shared store marking canvas nodes with validation errors without editing workflow-designer internals. */

import { useSyncExternalStore } from 'react';

const inspectorErrors = new Set<string>();
const domErrors = new Set<string>();
const listeners = new Set<() => void>();
let mergedSnapshot: ReadonlySet<string> = new Set();
let observer: MutationObserver | null = null;

function sameIds(a: ReadonlySet<string>, b: ReadonlySet<string>): boolean {
  if (a.size !== b.size) {
    return false;
  }
  for (const item of a) {
    if (!b.has(item)) {
      return false;
    }
  }
  return true;
}

function recompute(): void {
  const next = new Set<string>([...inspectorErrors, ...domErrors]);
  if (sameIds(next, mergedSnapshot)) {
    return;
  }
  mergedSnapshot = next;
  for (const listener of listeners) {
    listener();
  }
}

function syncDomErrors(): void {
  if (typeof document === 'undefined') {
    return;
  }
  const next = new Set<string>();
  const items = document.querySelectorAll('[data-testid^="wf.validation.issue."]');
  items.forEach((el) => {
    const id = (el.getAttribute('data-node-id') ?? '').trim();
    if (id) {
      next.add(id);
    }
  });
  if (!sameIds(next, domErrors)) {
    domErrors.clear();
    next.forEach((id) => domErrors.add(id));
    recompute();
  }
}

function ensureObserver(): void {
  if (observer || typeof document === 'undefined' || typeof MutationObserver === 'undefined') {
    return;
  }
  syncDomErrors();
  observer = new MutationObserver(() => syncDomErrors());
  observer.observe(document.body, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['data-node-id'],
  });
}

export function subscribePinNodeErrors(listener: () => void): () => void {
  ensureObserver();
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function getPinErrorNodeIds(): ReadonlySet<string> {
  syncDomErrors();
  return mergedSnapshot;
}

export function setInspectorPinNodeError(nodeId: string, hasError: boolean): void {
  if (!nodeId) {
    return;
  }
  if (hasError) {
    inspectorErrors.add(nodeId);
  } else {
    inspectorErrors.delete(nodeId);
  }
  recompute();
}

export function useHasNodeValidationError(nodeId: string): boolean {
  return useSyncExternalStore(subscribePinNodeErrors, () => getSnapshotFor(nodeId));
}

function getSnapshotFor(nodeId: string): boolean {
  return mergedSnapshot.has(nodeId);
}
