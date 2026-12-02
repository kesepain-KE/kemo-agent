import { describe, expect, it } from 'vitest'
import { newStreamText, streamTextUnits } from './streamReveal'

describe('stream text boundaries', () => {
  it('groups up to three Han graphemes while keeping words, emoji and whitespace intact', () => {
    const text = '先做中文， then café 👨‍👩‍👧‍👦\n  不换结构'
    const { units } = streamTextUnits(text, 0)
    expect(units).toEqual(['先做中', '文', '，', ' ', 'then', ' ', 'café', ' ', '👨‍👩‍👧‍👦', '\n', ' ', ' ', '不换结', '构'])
    expect(units.join('')).toBe(text)
  })

  it.each([
    ['mic', 'microphone'],
    ['e', 'é'],
    ['👩', '👩‍💻'],
    ['🇨', '🇨🇳'],
  ])('does not split the word or grapheme completed across chunks: %s', (prefix, joined) => {
    const suffix = ' 中文'
    const { start, units } = streamTextUnits(joined + suffix, prefix.length)
    expect(start).toBe(joined.length)
    expect(units.join('')).toBe(suffix)
  })

  it('keeps punctuation separate without cutting a long English word', () => {
    const word = 'a'.repeat(30)
    const { units } = streamTextUnits('「正文」 ' + word, 0)
    expect(units).toEqual(['「', '正文', '」', ' ', word])
  })

  it('uses a static baseline for rewrites or large bursts', () => {
    expect(newStreamText('原来的内容', '重写了内容')).toBeUndefined()
    expect(newStreamText('已有', '已有' + '新'.repeat(1000))).toBeUndefined()
    expect(newStreamText('已有', '已有新文')).toBe(2)
  })
})
