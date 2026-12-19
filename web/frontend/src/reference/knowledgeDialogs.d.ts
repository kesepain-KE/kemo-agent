import type { KnowledgeEntryRef } from '../store/knowledgeClipboard'
export const SCOPE_LABEL: Record<string, string>
export function parentPath(path: string): string
export function joinPath(path: string, name: string): string
export function pathDialog(entry: KnowledgeEntryRef, mode: 'file' | 'rename', canLeave: () => Promise<boolean>, updated: (path: string) => void): void
export function openKnowledgeZoom(entry: KnowledgeEntryRef, content: string, links: import('../components/workspace/workspaceFileLink').DocumentLinks | null): void
