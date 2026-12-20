import { flushSync } from 'react-dom'

let current: ViewTransition | undefined

// 仅用户主动切换时捕获一次画面；读入偏好和普通页面导航不做过渡。
export function revealTheme(button: HTMLElement, apply: () => void, shape: 'fan' | 'semicircle' = 'semicircle') {
  if (!document.startViewTransition || window.matchMedia('(prefers-reduced-motion: reduce)').matches
    || button.getAttribute('aria-checked') === 'true') {
    apply()
    return
  }
  const rect = button.getBoundingClientRect()
  const x = rect.left + rect.width / 2
  const y = rect.top + rect.height / 2
  // 顶栏从近侧顶角扇出；设置卡从近侧边缘沿半圆展开。
  const edgeX = x > innerWidth / 2 ? innerWidth : 0
  const edgeY = shape === 'fan' ? 0 : y
  const radius = Math.hypot(innerWidth, Math.max(edgeY, innerHeight - edgeY))
  const root = document.documentElement
  root.dataset.themeReveal = ''
  root.style.setProperty('--theme-origin', `${x}px ${y}px`)
  root.style.setProperty('--theme-edge', `${edgeX}px ${edgeY}px`)
  root.style.setProperty('--theme-radius', `${radius}px`)
  const transition = document.startViewTransition(() => flushSync(apply))
  current = transition
  const cleanup = () => {
    if (current !== transition) return
    current = undefined
    delete root.dataset.themeReveal
    root.style.removeProperty('--theme-origin')
    root.style.removeProperty('--theme-edge')
    root.style.removeProperty('--theme-radius')
  }
  void transition.finished.then(cleanup, cleanup)
  // 快速连点时前一次过渡可被浏览器跳过，不影响偏好保存。
  void transition.ready.catch(() => {})
}
