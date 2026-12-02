const graphemes = new Intl.Segmenter(undefined, { granularity: 'grapheme' })
const words = new Intl.Segmenter(undefined, { granularity: 'word' })
const han = /^\p{Script=Han}/u

export const MAX_REVEAL_UNITS = 96
const maxDeltaLength = 240

export function newStreamText(previous: string, source: string) {
  return source.startsWith(previous) && source.length - previous.length <= maxDeltaLength
    ? previous.length : undefined
}

export function streamTextUnits(source: string, from: number) {
  const chars = graphemes.segment(source)
  const tokens = words.segment(source)
  const align = (offset: number) => {
    const char = chars.containing(offset)
    return char && char.index < offset ? char.index + char.segment.length : offset
  }
  let start = align(from)
  const word = tokens.containing(start)
  if (word?.isWordLike && word.index < start && !han.test(word.segment)) {
    // A suffix extending a previously displayed word belongs to that word.
    start = align(word.index + word.segment.length)
  }

  const units: string[] = []
  for (let index = start; index < source.length;) {
    const char = chars.containing(index)!
    let end = index + char.segment.length
    if (han.test(char.segment)) {
      for (let count = 1; count < 3 && end < source.length; count++) {
        const next = chars.containing(end)!
        if (!han.test(next.segment)) break
        end += next.segment.length
      }
    } else {
      const word = tokens.containing(index)
      if (word?.isWordLike && word.index === index) end = align(index + word.segment.length)
    }
    units.push(source.slice(index, end))
    index = end
  }
  return { start, units }
}

