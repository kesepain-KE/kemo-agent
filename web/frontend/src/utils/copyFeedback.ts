export function copyFeedbackDuration(): number {
  const duration = getComputedStyle(document.documentElement).getPropertyValue('--dur-copy-feedback').trim()
  const value = Number.parseFloat(duration)
  return (duration.endsWith('s') && !duration.endsWith('ms') ? value * 1000 : value) || 2500
}
