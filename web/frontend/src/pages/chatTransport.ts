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

export async function executeStopRequest(
  request: () => Promise<unknown>,
  onFailure: (error: unknown) => void,
) {
  try {
    await request()
    return true
  } catch (error) {
    onFailure(error)
    return false
  }
}
