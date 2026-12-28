import type { RunEvent } from '../types/api'

export function createDeltaEventBatcher(apply: (events: RunEvent[]) => void) {
  let pending: RunEvent[] = []
  let frame: number | undefined
  const flush = () => {
    if (frame !== undefined) window.cancelAnimationFrame(frame)
    frame = undefined
    if (!pending.length) return
    const events = pending
    pending = []
    apply(events)
  }
  const push = (event: RunEvent) => {
    pending.push(event)
    if (document.hidden) flush()
    else frame ??= window.requestAnimationFrame(flush)
  }
  const onVisibility = () => { if (document.hidden) flush() }
  document.addEventListener('visibilitychange', onVisibility)
  const dispose = () => {
    document.removeEventListener('visibilitychange', onVisibility)
    flush()
  }
  return { push, flush, dispose }
}

export async function executeStopRequest<T>(
  request: () => Promise<T>,
  onFailure: (error: unknown) => void,
  onAccepted?: (value: T) => void,
) {
  try {
    const value = await request()
    onAccepted?.(value)
    return true
  } catch (error) {
    onFailure(error)
    return false
  }
}
