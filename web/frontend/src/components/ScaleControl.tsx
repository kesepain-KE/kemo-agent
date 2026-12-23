import { useRef, useState } from 'react'
import { KemoIcon } from './KemoIcon'
import styles from './ScaleControl.module.css'

type Props<T extends string> = {
  label: string
  icon: string
  choices: readonly [T, T, T]
  value: T
  describe: (value: T) => string
  onSelect: (value: T) => void
}

// 拖动只移动滑块；松开才应用字号，避免拖动过程中整页重排或重复写入偏好。
export function ScaleControl<T extends string>({ label, icon, choices, value, describe, onSelect }: Props<T>) {
  const [preview, setPreview] = useState<number>()
  const drag = useRef<number | null>(null)
  const index = preview ?? choices.indexOf(value)
  const select = (i: number) => {
    if (choices[i] !== value) onSelect(choices[i])
  }
  return <label data-choice-row className={styles.control}>
    <span className={styles.heading}><KemoIcon name={icon} />{label}</span>
    <span className={styles.track}>
      <span className={styles.thumb} style={{ transform: 'translateX(' + index * 100 + '%)' }} />
      {choices.map((choice, i) => <span key={choice} aria-hidden="true" data-active={index === i}
        className={styles.tick}>{describe(choice)}</span>)}
      <input type="range" aria-label={label} min={0} max={choices.length - 1} step={1}
        value={index} aria-valuetext={describe(choices[index])}
        onPointerDown={event => {
          if (event.button !== 0 || drag.current !== null) return
          drag.current = event.pointerId
          event.currentTarget.setPointerCapture?.(event.pointerId)
        }}
        onChange={event => {
          const next = event.currentTarget.valueAsNumber
          if (drag.current === null) select(next)
          else setPreview(next)
        }}
        onPointerUp={event => {
          if (drag.current !== event.pointerId) return
          drag.current = null
          setPreview(undefined)
          select(event.currentTarget.valueAsNumber)
        }}
        onLostPointerCapture={() => { drag.current = null; setPreview(undefined) }}
        onPointerCancel={() => { drag.current = null; setPreview(undefined) }} />
    </span>
  </label>
}
