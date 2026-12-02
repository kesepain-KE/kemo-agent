import { memo, type RefObject, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { MAX_REVEAL_UNITS, newStreamText, streamTextUnits } from './streamReveal'

const revealClass = 'stream-text-reveal'

function appendText(node: HTMLElement, text: string) {
  if (!text) return
  if (node.lastChild instanceof Text) node.lastChild.appendData(text)
  else node.append(document.createTextNode(text))
}

function preserveSelection(node: HTMLElement) {
  const selection = window.getSelection()
  if (!selection || selection.isCollapsed) return
  const { anchorNode, anchorOffset, focusNode, focusOffset } = selection
  if (!anchorNode || !focusNode || !node.contains(anchorNode) && !node.contains(focusNode)) return
  function point(target: Node, offset: number) {
    if (!node.contains(target)) return () => ({ target, offset })
    const range = document.createRange()
    range.selectNodeContents(node)
    range.setEnd(target, offset)
    const index = range.toString().length
    return () => {
      const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT)
      let rest = index
      for (let text = walker.nextNode() as Text | null; text; text = walker.nextNode() as Text | null) {
        if (rest <= text.length) return { target: text, offset: rest }
        rest -= text.length
      }
      return { target: node, offset: node.childNodes.length }
    }
  }
  const anchor = point(anchorNode, anchorOffset)
  const focus = point(focusNode, focusOffset)
  return () => {
    const a = anchor()
    const f = focus()
    if (selection.anchorNode !== a.target || selection.anchorOffset !== a.offset
        || selection.focusNode !== f.target || selection.focusOffset !== f.offset) {
      selection.setBaseAndExtent(a.target, a.offset, f.target, f.offset)
    }
  }
}

function settle(node: HTMLElement, through: ChildNode | null = node.lastChild) {
  if (!node.firstElementChild || !through) return
  const restore = preserveSelection(node)
  const head = node.firstChild instanceof Text ? node.firstChild : node.insertBefore(document.createTextNode(''), node.firstChild)
  const end = through.nextSibling
  let text = ''
  while (head.nextSibling !== end) {
    const next = head.nextSibling!
    text += next.textContent
    next.remove()
  }
  head.appendData(text)
  restore?.()
}

export function useStreamTextStart(text: string, enabled: boolean, boundary?: string) {
  const previous = useRef<{ text: string; boundary?: string }>({ text: '' })
  const from = enabled && boundary === previous.current.boundary ? newStreamText(previous.current.text, text) : undefined
  useLayoutEffect(() => { previous.current = { text, boundary } }, [text, boundary])
  return from
}

// React owns the leaf; its text children stay in place across append and CSS cleanup.
export const StreamText = memo(function StreamText({ text, from }: {
  text: string; from?: number
}) {
  const ref = useRef<HTMLSpanElement>(null)
  const previous = useRef('')
  const batches = useRef(new WeakSet<HTMLElement>())

  useLayoutEffect(() => {
    const node = ref.current!
    const old = previous.current
    previous.current = text
    if (!text.startsWith(old)) {
      node.textContent = text
      return
    }
    if (from === undefined) {
      settle(node)
      appendText(node, text.slice(old.length))
      return
    }

    if (text === old) return
    const offset = Math.min(text.length, Math.max(from, old.length))
    const { start, units } = streamTextUnits(text, offset)
    if (start > offset || node.childElementCount + units.length > MAX_REVEAL_UNITS || units.length === 0) {
      settle(node)
    }
    if (units.length > MAX_REVEAL_UNITS) {
      appendText(node, text.slice(old.length))
      return
    }
    appendText(node, text.slice(old.length, start))
    let last: HTMLElement | undefined
    let revealIndex = 0
    for (const unit of units) {
      if (!unit.trim()) {
        appendText(node, unit)
      } else {
        last = document.createElement('span')
        last.className = revealClass
        // 相邻单元错开 30ms，形成水墨晕染节奏；封顶避免长批次尾字等待过久。
        last.style.animationDelay = `${Math.min(revealIndex * 30, 300)}ms`
        revealIndex += 1
        last.textContent = unit
        node.append(last)
      }
    }
    if (last) batches.current.add(last)
  }, [text, from])

  return <span ref={ref} onAnimationEnd={event => {
    if (event.target instanceof HTMLElement && batches.current.has(event.target)) {
      settle(event.currentTarget, event.target)
    }
  }} />
})

const motionQuery = '(prefers-reduced-motion: reduce)'

function subscribeMotion(change: () => void) {
  const media = window.matchMedia?.(motionQuery)
  media?.addEventListener('change', change)
  document.addEventListener('visibilitychange', change)
  return () => {
    media?.removeEventListener('change', change)
    document.removeEventListener('visibilitychange', change)
  }
}

function motionAllowed() {
  return !document.hidden && !window.matchMedia?.(motionQuery).matches
}

const noSubscription = () => () => {}
const inactive = () => false

export function useLiveTextMotion(ref: RefObject<HTMLElement | null>, enabled: boolean) {
  const allowed = useSyncExternalStore(enabled ? subscribeMotion : noSubscription, enabled ? motionAllowed : inactive)
  const [onscreen, setOnscreen] = useState(true)
  useEffect(() => {
    if (!enabled || !ref.current || typeof IntersectionObserver === 'undefined') return
    const observer = new IntersectionObserver(([entry]) => setOnscreen(entry.isIntersecting))
    observer.observe(ref.current)
    return () => observer.disconnect()
  }, [enabled, ref])
  return allowed && onscreen
}

export function useStreamResize(ref: RefObject<HTMLElement | null>, onResize?: () => void) {
  useLayoutEffect(() => {
    if (!onResize || !ref.current || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(onResize)
    observer.observe(ref.current)
    return () => observer.disconnect()
  }, [ref, onResize])
}
