export function copyFeedbackDuration(): number {
  return Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--dur-copy-feedback')) || 2500
}
