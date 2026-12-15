export const RUNTIME_TABS: Array<{ key: string; label: string; icon: string }>
export function renderStatusPanel(ctx: {
  user: string; active: boolean; viewState: object; navigate: (path: string, extra?: Record<string, string>) => void
  mountMarkdown: (text: string) => HTMLElement; refreshLogs?: () => Promise<void>
}, view: { tab: string; runtime?: unknown }): { element: HTMLElement; dispose: () => void }
