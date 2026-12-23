/** Minimal DOM factory contract for consumers testing user-content preservation. */
type Tag<Spec extends string> = Spec extends `${infer Name}.${string}` | `${infer Name}#${string}` ? Name : Spec
export function h<S extends string>(spec: S, props?: unknown, ...children: unknown[]):
  Tag<S> extends keyof HTMLElementTagNameMap ? HTMLElementTagNameMap[Tag<S>] : Tag<S> extends 'svg' ? SVGSVGElement : HTMLElement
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
export function fmtDateTime(value: string | number | Date, opts?: { timeOnly?: boolean; dateOnly?: boolean }): string
type Dialog = { overlay: HTMLElement; close(): void }
export const Overlay: {
  stack: Dialog[]
  modal(options: { title?: string; sub?: string; body?: Node; foot?: Node[]; [key: string]: unknown }): Dialog
  confirm(options: { title: string; description?: string; detail?: string | Node; confirmLabel?: string; tone?: string }): Promise<boolean> }
export { toast } from './runtime.js'
export * as Api from '../api/client'
export { icon } from './icons.js'
export const Store: { user: string; sessionId: string; running: boolean }
export const Current: typeof Store & {
  active: boolean
  busy: boolean
  mountPanel(panel: unknown, options: object): HTMLElement
  mountMarkdown(content: string, options: object): HTMLElement
}
export function closeOverlays(options?: { preserveIndependent?: boolean }): void
export function $$(selector: string, root?: ParentNode): HTMLElement[]
export function fill(element: HTMLElement, ...children: unknown[]): void
export function clamp(value: number, low: number, high: number): number
export function emptyState(options?: object): HTMLElement
export function pageHead(options: object): HTMLElement
export function statTile(label: string, value: unknown, options?: object): HTMLElement
export function statusBadge(status: string, label?: string): HTMLElement
export function makeSwitch(on: boolean, change: (next: boolean) => unknown, options?: object): HTMLButtonElement
export function makeCopyButton(text: string, label?: string): HTMLElement
export function makePager(page: number, pages: number, select: (page: number) => void): HTMLElement | null
export function readDetail<T>(fn: () => Promise<T>, onResult: (result: T) => void): Promise<void>
export function renderMarkdownWithWidgets(content: unknown, options?: object): HTMLElement
export const Bus: { emit(event: string, payload: { text: string }): void }
