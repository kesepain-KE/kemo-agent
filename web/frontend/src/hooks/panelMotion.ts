export function panelMotion(panel: HTMLElement, origin: DOMRect | undefined, growing: boolean, dismiss = false) {
  if (!panel.animate || window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) return
  const box = panel.getBoundingClientRect()
  if (!box.width || !box.height) return
  let transform = 'translateY(12px) scale(.96)'
  if (origin?.width && origin.height) {
    const x = origin.left - box.left + (origin.width - box.width) / 2
    const y = origin.top - box.top + (origin.height - box.height) / 2
    transform = `translate(${x}px, ${y}px) scale(${origin.width / box.width}, ${origin.height / box.height})`
  }
  const frames = [{ transform, opacity: dismiss ? 0 : origin ? .85 : .3 }, { transform: 'none', opacity: 1 }]
  return panel.animate(dismiss ? frames.reverse() : frames, {
    duration: growing ? 390 : 275,
    easing: growing ? 'cubic-bezier(.22,1,.36,1)' : 'cubic-bezier(.42,0,.35,1)',
    fill: dismiss ? 'forwards' : 'none',
  })
}
