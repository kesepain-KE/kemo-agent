/** Minimal DOM factory contract for consumers testing user-content preservation. */
export function h(spec: string, props?: unknown, ...children: unknown[]): HTMLElement
export function fmtThousands(value: number): string
export function fmtNum(value: number): string
export function statusText(state: string): string
export function setContext(ctx: object): void
export function statusTone(value: string): string
export function navigate(path: string, params?: Record<string, string>): void
export function copyText(text: string): Promise<void>
type RefreshResult = void | boolean | { isSuccess: boolean }
export function manualRefresh(work: () => Promise<RefreshResult | RefreshResult[]>, mode?: 'refresh' | 'read'): Promise<void>
export function countRefresh(): void
export function refreshPage(mode?: 'refresh' | 'read'): Promise<void>
export function mutate(fn: () => Promise<unknown>, message: string, after?: () => void): Promise<boolean>
export function chooseFile(accept: string, maxMiB: number, fn: (file: File) => void): void
export function downloadUrl(url: string): void
export function fmtBytes(size: number): string
export function fmtRelative(value: string | number): string
export function fmtDuration(value: number): string
export function fmtDateTime(value: string | number): string
export const Overlay: { confirm(options: { title: string; description?: string; detail?: string; confirmLabel?: string; tone?: string }): Promise<boolean> }
export { toast } from './runtime.js'
