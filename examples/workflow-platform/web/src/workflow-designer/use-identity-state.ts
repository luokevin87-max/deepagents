import { useEffect, useMemo, useRef, useState } from 'react';
import { DEFAULT_API_BASE, fetchMe } from '../api/workflow-api';
import { ALL_PERMISSION_NAMES, buildIdentitySelection, createAuthFetch } from '../identity';

/** Identity and `/me` permissions shared by the compatibility topbar and designer controller. */
export function useIdentityState() {
  const [presetId, setPresetId] = useState<string>('local');
  const [customUserId, setCustomUserId] = useState<string>('');
  const [customRolesText, setCustomRolesText] = useState<string>('');
  const identity = useMemo(
    () => buildIdentitySelection(presetId, customUserId, customRolesText),
    [presetId, customUserId, customRolesText],
  );
  const identityHeadersRef = useRef<Record<string, string>>(identity.headers);
  identityHeadersRef.current = identity.headers;
  const authFetch = useMemo(() => createAuthFetch(() => identityHeadersRef.current), []);
  const [meInfo, setMeInfo] = useState<{ user_id: string; roles: string[]; permissions: string[] } | null>(null);
  const [permissions, setPermissions] = useState<string[]>(() => [...ALL_PERMISSION_NAMES]);

  useEffect(() => {
    let cancelled = false;
    setPermissions(identity.permissions);
    setMeInfo(null);
    fetchMe(DEFAULT_API_BASE, authFetch)
      .then((me) => {
        if (!cancelled && me && Array.isArray(me.permissions)) {
          setMeInfo(me);
          setPermissions(me.permissions);
        }
      })
      .catch(() => {
        // Backend unavailable or legacy mock without /me: keep derived preset permissions.
      });
    return () => {
      cancelled = true;
    };
  }, [identity, authFetch]);

  return {
    presetId,
    setPresetId,
    customUserId,
    setCustomUserId,
    customRolesText,
    setCustomRolesText,
    identity,
    authFetch,
    meInfo,
    permissions,
  };
}
