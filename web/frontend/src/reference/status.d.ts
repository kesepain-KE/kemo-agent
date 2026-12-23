export const RUNTIME_TABS: Array<{ key: string; label: string; icon: string }>
export function renderStatusPanel(ctx: {
  user: string; active: boolean; viewState: object; navigate: (path: string, extra?: Record<string, string>) => void
  refreshLogs?: () => Promise<boolean>
}, view: { tab: string; runtime?: unknown; capability?: unknown; capabilityPending?: boolean; capabilityError?: string; context?: { max_tokens?: number } }): { element: HTMLElement; dispose: () => void }
