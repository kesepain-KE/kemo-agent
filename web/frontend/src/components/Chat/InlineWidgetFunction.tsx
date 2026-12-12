import { useState } from 'react'
import { RotateCcw } from 'lucide-react'
import { t, useLanguage } from '../../i18n'
import { WidgetHeader } from './InlineWidgetPrimitives'
import { coefficientRange, type ComponentPropsMap } from './inlineWidgetSchemas'
import { MathFormula } from './MathFormula'
import styles from './InlineWidget.module.css'

type FunctionProps = Extract<ComponentPropsMap['interactive-visual'], { kind: 'function' }>
const coefficients = ['a', 'b', 'c'] as const
const ticks = [0, .25, .5, .75, 1]

function evaluate([a, b, c]: FunctionProps['coefficients'], x: number) {
  return (a * x + b) * x + c
}

function maxMagnitude(values: FunctionProps['coefficients'], min: number, max: number) {
  const [a, b] = values
  const vertex = a === 0 ? min : Math.min(max, Math.max(min, -b / (2 * a)))
  return Math.max(...[min, vertex, max].map((x) => Math.abs(evaluate(values, x))))
}

export function FunctionVisualWidget({ props }: { props: FunctionProps }) {
  const language = useLanguage()
  const { title, description, coefficients: initial, x_range: [xMin, xMax] } = props
  const [values, setValues] = useState(initial)
  const [position, setPosition] = useState(50)
  // Keep the original Y scale while the curve fits it so changing a coefficient visibly moves the curve.
  const base = Math.max(1, maxMagnitude(initial, xMin, xMax))
  const yMax = base * Math.max(2.5, Math.ceil(1.05 * maxMagnitude(values, xMin, xMax) / base))
  const yMin = -yMax

  const xAt = (fraction: number) => xMin + fraction * (xMax - xMin)
  const toX = (x: number) => 82 + (x - xMin) * 530 / (xMax - xMin)
  const toY = (y: number) => 222 - (y - yMin) / (yMax - yMin) * 202
  const x = xAt(position / 100)
  const y = evaluate(values, x)
  const points = Array.from({ length: 81 }, (_, i) => xAt(i / 80))
    .map((value) => [toX(value), toY(evaluate(values, value))].join(',')).join(' ')
  const number = new Intl.NumberFormat(language, { maximumSignificantDigits: 4 })
  const graphLabel = title || t('函数图像')
  const resetLabel = t('重置参数')

  return (
    <section className={styles.widget} aria-label={graphLabel}>
      <WidgetHeader title={graphLabel} description={description} />
      <div className={styles.functionHeading}>
        <MathFormula source="y = ax^2 + bx + c" />
        <button type="button" className={styles.orbitControlButton} aria-label={resetLabel} title={resetLabel}
          onClick={() => { setValues(initial); setPosition(50) }}>
          <RotateCcw size={14} aria-hidden="true" />
        </button>
      </div>
      <svg className={styles.functionPlot} viewBox="0 0 640 250" role="img" aria-label={t('函数曲线')}>
        {ticks.map((fraction) => {
          const xTick = xAt(fraction)
          const yTick = yMin + (yMax - yMin) * fraction
          return (
            <g key={fraction} aria-hidden="true">
              <line x1={82} x2={612} y1={toY(yTick)} y2={toY(yTick)} />
              <text x={72} y={toY(yTick) + 4} textAnchor="end">{number.format(yTick)}</text>
              <line x1={toX(xTick)} x2={toX(xTick)} y1={20} y2={222} />
              <text x={toX(xTick)} y={242} textAnchor="middle">{number.format(xTick)}</text>
            </g>
          )
        })}
        <line className={styles.functionAxis} x1={82} x2={612} y1={toY(0)} y2={toY(0)} />
        {xMin <= 0 && xMax >= 0 ? <line className={styles.functionAxis} x1={toX(0)} x2={toX(0)} y1={20} y2={222} /> : null}
        <polyline className={styles.linePath} points={points} />
        <line className={styles.functionCursor} x1={toX(x)} x2={toX(x)} y1={20} y2={222} />
        <circle className={styles.functionPoint} cx={toX(x)} cy={toY(y)} r={5} />
      </svg>
      <div className={styles.functionControls}>
        {coefficients.map((name, i) => (
          <label key={name} className={styles.orbitRange}>
            <span>{name}</span>
            <input aria-label={name} type="range" {...coefficientRange} value={values[i]} onChange={(event) => {
              const value = event.currentTarget.valueAsNumber
              setValues((current) => {
                const next = [...current] as typeof current
                next[i] = value
                return next
              })
            }} />
            <span className={styles.functionValue}>{number.format(values[i])}</span>
          </label>
        ))}
        <label className={styles.orbitRange}>
          <span>x</span>
          <input aria-label="x" aria-valuetext={number.format(x)} type="range" min={0} max={100} step={1}
            value={position} onChange={(event) => setPosition(event.currentTarget.valueAsNumber)} />
          <span className={styles.functionValue}>{number.format(x)}</span>
        </label>
      </div>
      <output className={styles.functionResult}>x = {number.format(x)} · y = {number.format(y)}</output>
    </section>
  )
}
