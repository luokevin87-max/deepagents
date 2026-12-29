/** 撤销/重做快捷键判定：输入框内不劫持原生撤销，画布外 Ctrl/Cmd+Z 与 Shift+Cmd+Z 生效。 */

export type UndoRedoShortcut = 'undo' | 'redo';

function tagNameOf(target: EventTarget | null): string {
  const element = target as { tagName?: unknown; isContentEditable?: unknown } | null;
  if (!element || typeof element.tagName !== 'string') {
    return '';
  }
  return element.tagName.toLowerCase();
}

/** 事件是否来自可输入控件（input/textarea/select/contenteditable），此时不接管快捷键。 */
export function isEditableTarget(target: EventTarget | null): boolean {
  const element = target as { isContentEditable?: unknown } | null;
  if (element && element.isContentEditable === true) {
    return true;
  }
  const tag = tagNameOf(target);
  return tag === 'input' || tag === 'textarea' || tag === 'select';
}

/** 识别撤销/重做快捷键（Cmd/Ctrl+Z 撤销，加 Shift 重做）；非快捷键返回 null。 */
export function undoRedoShortcut(event: Pick<KeyboardEvent, 'key' | 'metaKey' | 'ctrlKey' | 'shiftKey' | 'altKey'>): UndoRedoShortcut | null {
  if (event.altKey || (!event.metaKey && !event.ctrlKey)) {
    return null;
  }
  if (typeof event.key !== 'string' || event.key.toLowerCase() !== 'z') {
    return null;
  }
  return event.shiftKey ? 'redo' : 'undo';
}
