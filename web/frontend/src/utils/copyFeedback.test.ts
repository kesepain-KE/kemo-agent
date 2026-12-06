import { afterEach, expect, it } from 'vitest'
import { copyFeedbackDuration } from './copyFeedback'

afterEach(() => document.documentElement.style.removeProperty('--dur-copy-feedback'))

it.each(['2500ms', '2.5s'])('reads the copy feedback delay from CSS as milliseconds (%s)', duration => {
  document.documentElement.style.setProperty('--dur-copy-feedback', duration)
  expect(copyFeedbackDuration()).toBe(2500)
})
