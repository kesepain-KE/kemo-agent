import { memo, useMemo } from 'react'
import katex from 'katex'
import 'katex/dist/katex.min.css'
import styles from './MarkdownMessage.module.css'

export const MathFormula = memo(function MathFormula({ source, display = false }: { source: string; display?: boolean }) {
  const html = useMemo(() => {
    try {
      return katex.renderToString(source, {
        displayMode: display, trust: false, strict: 'ignore', maxSize: 20, maxExpand: 500,
      })
    } catch (error) {
      if (error instanceof katex.ParseError) return null
      throw error
    }
  }, [source, display])

  const result = html === null
    ? <code className={styles.mathFallback}>{source}</code>
    : <span dangerouslySetInnerHTML={{ __html: html }} />
  return display ? <div className={styles.mathDisplay}>{result}</div> : result
})
