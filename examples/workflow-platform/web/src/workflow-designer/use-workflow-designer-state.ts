import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { FreeLayoutPluginContext, WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import {
  DEFAULT_API_BASE,
  fetchBusinessTemplates,
  fetchMe,
  fetchRegistryCatalog,
} from '../api/workflow-api';
import type { BusinessTemplateItem } from '../business-templates';
import { FALLBACK_BUSINESS_TEMPLATES, mergeBusinessTemplates } from '../business-templates';
import { buildIdentitySelection, createAuthFetch } from '../identity';
import type { IdentitySelection } from '../identity';
import { defaultRegistryCatalog, filterNonInvoicePresets } from '../registry-catalog';
import type { RegistryCatalog } from '../registry-catalog';
import { CONDITION_INVOICE_IR, DEFAULT_RUN_INPUT_TEXT } from '../templates/invoice';
import { GENERIC_APPROVAL_IR } from '../templates/generic';
import type {
  IRNode,
  ValidationIssue,
  VariableOption,
  WorkflowIR,
} from '../types/workflow-ir';
import { cloneJson, fromCanvasJSON, toCanvasJSON } from '../workflow-adapter/adapter';
import {
  defaultTrialFieldText,
  resolveInitialDemoPresets,
  trialInputFields,
} from './designer-constants';

/** Options accepted by `useWorkflowDesignerController`; all fields are optional. */
export interface UseWorkflowDesignerOptions {
  initialDemoPresets?: boolean;
  identity?: IdentitySelection;
  authFetch?: typeof fetch;
  permissions?: string[];
  demoPresets?: boolean;
  activeView?: string;
}

/** Shared foundational state and refs used by the specialized designer hooks. */
export function useWorkflowDesignerState(options: UseWorkflowDesignerOptions = {}) {
  const ctxRef = useRef<FreeLayoutPluginContext | null>(null);
  const initialDemoRef = useRef<boolean>(
    options.demoPresets ?? resolveInitialDemoPresets(options.initialDemoPresets),
  );
  const initialTemplateRef = useRef<WorkflowIR>(
    cloneJson(initialDemoRef.current ? CONDITION_INVOICE_IR : GENERIC_APPROVAL_IR),
  );
  const [internalShowDemoPresets, setShowDemoPresets] = useState<boolean>(initialDemoRef.current);
  const showDemoPresets = options.demoPresets ?? internalShowDemoPresets;
  const [ir, setIr] = useState<WorkflowIR>(() => cloneJson(initialTemplateRef.current));
  const [selectedNodeId, setSelectedNodeId] = useState<string>(() =>
    initialDemoRef.current ? 'verify_invoice' : 'amount_check',
  );
  const [inputText, setInputText] = useState<Record<string, string>>(() => ({
    ...DEFAULT_RUN_INPUT_TEXT,
    request_title: '团队办公用品采购申请',
  }));
  const [previewVersion, setPreviewVersion] = useState<import('../types/workflow-ir').WorkflowVersion | null>(null);
  const [isRunning, setIsRunning] = useState<boolean>(false);
  const [validationIssues, setValidationIssues] = useState<ValidationIssue[] | null>(null);
  const [validationSummary, setValidationSummary] = useState<string>('');
  const [highlightedFieldPath, setHighlightedFieldPath] = useState<string | null>(null);
  const [serverCatalog, setServerCatalog] = useState<Record<string, VariableOption[]> | undefined>(undefined);
  const [validationModalOpen, setValidationModalOpen] = useState<boolean>(false);
  const [validationValid, setValidationValid] = useState<boolean>(false);
  const [highlightedIssueKey, setHighlightedIssueKey] = useState<string | null>(null);
  const [fullCatalog, setFullCatalog] = useState<RegistryCatalog>(() => defaultRegistryCatalog());
  const [businessTemplates, setBusinessTemplates] = useState<BusinessTemplateItem[]>(() => [
    ...FALLBACK_BUSINESS_TEMPLATES,
  ]);

  const fallbackIdentity = useMemo(() => buildIdentitySelection('local', '', ''), []);
  const identity = options.identity ?? fallbackIdentity;
  const fallbackHeadersRef = useRef<Record<string, string>>(identity.headers);
  fallbackHeadersRef.current = identity.headers;
  const fallbackAuthFetch = useMemo(() => createAuthFetch(() => fallbackHeadersRef.current), []);
  const authFetch = options.authFetch ?? fallbackAuthFetch;
  const [localPermissions, setLocalPermissions] = useState<string[]>(() => [...identity.permissions]);

  useEffect(() => {
    if (options.permissions !== undefined) {
      return undefined;
    }
    let cancelled = false;
    setLocalPermissions(identity.permissions);
    fetchMe(DEFAULT_API_BASE, authFetch)
      .then((me) => {
        if (!cancelled && me && Array.isArray(me.permissions)) {
          setLocalPermissions(me.permissions);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [identity, authFetch, options.permissions]);

  const permissions = options.permissions ?? localPermissions;
  const canEdit = permissions.includes('edit');
  const canPublish = permissions.includes('publish');
  const canTrialRun = permissions.includes('run') || permissions.includes('edit');
  const readonly = previewVersion !== null || isRunning || !canEdit;

  const catalog = useMemo<RegistryCatalog>(
    () => (showDemoPresets ? fullCatalog : filterNonInvoicePresets(fullCatalog)),
    [fullCatalog, showDemoPresets],
  );
  const trialFields = trialInputFields(ir.input_schema);
  const selectedNode = useMemo<IRNode | undefined>(
    () => ir.nodes.find((node) => node.id === selectedNodeId) ?? ir.nodes[0],
    [ir.nodes, selectedNodeId],
  );

  const lastSnapshotRef = useRef<WorkflowIR>(cloneJson(initialTemplateRef.current));
  const previewReturnRef = useRef<{
    ir: WorkflowIR;
    canvas: WorkflowJSON;
    selectedNodeId: string;
  } | null>(null);

  useEffect(() => {
    setInputText((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const field of trialInputFields(ir.input_schema)) {
        if (!(field.name in next) || next[field.name] === undefined) {
          next[field.name] = defaultTrialFieldText(field);
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [ir.input_schema]);

  useEffect(() => {
    let cancelled = false;
    fetchBusinessTemplates(DEFAULT_API_BASE, authFetch)
      .then((items) => {
        if (!cancelled) {
          setBusinessTemplates(mergeBusinessTemplates(items));
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [authFetch]);

  useEffect(() => {
    let cancelled = false;
    fetchRegistryCatalog(DEFAULT_API_BASE, authFetch)
      .then((next) => {
        if (!cancelled) {
          setFullCatalog(next);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [authFetch]);

  const exportCurrentIr = useCallback((): WorkflowIR => {
    const ctx = ctxRef.current;
    const doc = ctx ? ctx.document.toJSON() : toCanvasJSON(ir);
    return fromCanvasJSON(doc, ir);
  }, [ir]);

  return {
    ctxRef,
    initialTemplateRef,
    showDemoPresets,
    setShowDemoPresets,
    ir,
    setIr,
    selectedNodeId,
    setSelectedNodeId,
    selectedNode,
    inputText,
    setInputText,
    trialFields,
    previewVersion,
    setPreviewVersion,
    isRunning,
    setIsRunning,
    validationIssues,
    setValidationIssues,
    validationSummary,
    setValidationSummary,
    highlightedFieldPath,
    setHighlightedFieldPath,
    serverCatalog,
    setServerCatalog,
    validationModalOpen,
    setValidationModalOpen,
    validationValid,
    setValidationValid,
    highlightedIssueKey,
    setHighlightedIssueKey,
    fullCatalog,
    setFullCatalog,
    catalog,
    businessTemplates,
    setBusinessTemplates,
    identity,
    authFetch,
    permissions,
    canEdit,
    canPublish,
    canTrialRun,
    readonly,
    lastSnapshotRef,
    previewReturnRef,
    exportCurrentIr,
    activeView: options.activeView ?? 'designer',
  };
}
