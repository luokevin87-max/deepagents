export interface MemoryFocusTarget {
  kind: 'scene' | 'user' | 'file' | 'session';
  id: string;
  filePath?: string;
}
