import { SpringSelect } from '../SpringSelect'
import { t as tr, useLanguage } from '../../i18n'
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Pause, Play, RotateCcw } from 'lucide-react'
import type { ComponentPropsMap } from './inlineWidgetSchemas'
import { WidgetHeader } from './InlineWidgetPrimitives'
import styles from './InlineWidget.module.css'

const orbitColors = {
  blue: '#4d9cff',
  cyan: '#55d6d2',
  amber: '#ffb347',
  violet: '#b18cff',
  rose: '#ff7d9c',
  green: '#62d38a',
  slate: '#aab7c6',
} as const

const motionQuery = '(prefers-reduced-motion: reduce)'

function reducedMotion() {
  return Boolean(window.matchMedia?.(motionQuery).matches)
}

export function OrbitVisualWidget({ id, props }: { id: string; props: Extract<ComponentPropsMap['interactive-visual'], { kind: 'orbit' }> }) {
  useLanguage()
  const { title, description, center, bodies, time_label: timeLabel } = props
  // 减弱动效偏好下默认静止，用户仍可手动播放。
  const [playing, setPlaying] = useState(() => !reducedMotion())
  const [speed, setSpeed] = useState(1)
  const [selected, setSelected] = useState(0)
  const maxOrbit = Math.max(...bodies.map((body) => body.orbit))
  const orbitSpacing = Math.min(31, 205 / maxOrbit)
  const centerX = 320
  const centerY = 142
  const selectedBody = bodies[selected] || bodies[0]

  // 时间保存在 ref 中，rAF 直接写 SVG 属性，避免每帧 setState 重渲染整棵组件树。
  const timeRef = useRef(0)
  const bodyRefs = useRef<Array<SVGCircleElement | null>>([])
  const haloRef = useRef<SVGCircleElement | null>(null)
  const rangeRef = useRef<HTMLInputElement | null>(null)
  const selectedRef = useRef(selected)
  selectedRef.current = selected

  const positionOf = useCallback((body: (typeof bodies)[number], time: number) => {
    const angle = ((body.angle || 0) * Math.PI) / 180 + (time * Math.PI * 2) / (body.period || 1)
    return {
      x: centerX + Math.cos(angle) * body.orbit * orbitSpacing,
      y: centerY + Math.sin(angle) * body.orbit * orbitSpacing * .6,
    }
  }, [orbitSpacing])

  const applyPositions = useCallback((time: number) => {
    bodies.forEach((body, index) => {
      const { x, y } = positionOf(body, time)
      const circle = bodyRefs.current[index]
      if (circle) {
        circle.setAttribute('cx', String(x))
        circle.setAttribute('cy', String(y))
      }
      if (index === selectedRef.current && haloRef.current) {
        haloRef.current.setAttribute('cx', String(x))
        haloRef.current.setAttribute('cy', String(y))
      }
    })
    if (rangeRef.current) rangeRef.current.value = String(Math.round(time * 100))
  }, [bodies, positionOf])

  // 每次 React 渲染后（如切换选中对象）把光环和天体对齐到当前时间。
  useLayoutEffect(() => { applyPositions(timeRef.current) })

  useEffect(() => {
    const media = window.matchMedia?.(motionQuery)
    if (!media) return undefined
    const onChange = () => { if (media.matches) setPlaying(false) }
    media.addEventListener('change', onChange)
    return () => media.removeEventListener('change', onChange)
  }, [])

  useEffect(() => {
    if (!playing) return undefined
    let frame = 0
    let previous = performance.now()
    const tick = (now: number) => {
      const elapsed = Math.min(80, now - previous)
      previous = now
      timeRef.current = (timeRef.current + elapsed * 0.000035 * speed) % 1
      applyPositions(timeRef.current)
      frame = window.requestAnimationFrame(tick)
    }
    frame = window.requestAnimationFrame(tick)
    return () => window.cancelAnimationFrame(frame)
  }, [playing, speed, applyPositions])

  const seek = (time: number) => {
    timeRef.current = time
    applyPositions(time)
  }

  const renderTime = timeRef.current
  const selectedPosition = selectedBody ? positionOf(selectedBody, renderTime) : null

  return (
    <section className={styles.widget} aria-label={title || '交互式轨道可视化'}>
      <WidgetHeader title={title} description={description} status={{ label: '交互可视化', tone: 'brand' }} />
      <div className={styles.orbitStage}>
        <svg className={styles.orbitSvg} viewBox="0 0 640 282" role="img" aria-label={`${title || '轨道可视化'}，${bodies.length} 个对象`}>
          <defs>
            <radialGradient id={`orbit-glow-${id}`}>
              <stop offset="0%" stopColor="#ffd36a" stopOpacity=".9" />
              <stop offset="100%" stopColor="#ffd36a" stopOpacity="0" />
            </radialGradient>
          </defs>
          <circle cx={centerX} cy={centerY} r="36" fill={`url(#orbit-glow-${id})`} />
          {Array.from({ length: maxOrbit }, (_, index) => (
            <circle className={styles.orbitRing} key={index} cx={centerX} cy={centerY} r={(index + 1) * orbitSpacing} />
          ))}
          <circle className={styles.orbitCenter} cx={centerX} cy={centerY} r="7" />
          <text className={styles.orbitCenterLabel} x={centerX} y={centerY + 24} textAnchor="middle">{center?.label || '中心'}</text>
          {selectedPosition ? (
            <circle
              ref={haloRef}
              className={styles.orbitBodyHalo}
              cx={selectedPosition.x}
              cy={selectedPosition.y}
              r={(selectedBody?.radius || 6) + 7}
            />
          ) : null}
          {bodies.map((body, index) => {
            const { x, y } = positionOf(body, renderTime)
            return (
              <circle
                key={`${body.label}-${index}`}
                ref={(node) => { bodyRefs.current[index] = node }}
                className={styles.orbitBody}
                cx={x}
                cy={y}
                r={body.radius || 6}
                fill={orbitColors[body.color || 'blue']}
                tabIndex={0}
                role="button"
                aria-label={body.label}
                onClick={() => setSelected(index)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault()
                    setSelected(index)
                  }
                }}
              />
            )
          })}
        </svg>
        <div className={styles.orbitLegend} aria-label="可视化对象">
          {bodies.map((body, index) => (
            <button
              type="button"
              className={`${styles.orbitLegendItem} ${index === selected ? styles.orbitLegendActive : ''}`}
              key={`${body.label}-legend`}
              onClick={() => setSelected(index)}
            >
              <i style={{ background: orbitColors[body.color || 'blue'] }} />
              <span>{body.label}</span>
            </button>
          ))}
        </div>
      </div>
      <div className={styles.orbitControls}>
        <button type="button" className={styles.orbitControlButton} onClick={() => setPlaying((value) => !value)} aria-label={playing ? '暂停动画' : '播放动画'}>
          {playing ? <Pause size={14} /> : <Play size={14} />}
          {playing ? tr('暂停') : '播放'}
        </button>
        <button type="button" className={styles.orbitControlButton} onClick={() => seek(0)} aria-label="重置动画">
          <RotateCcw size={14} />重置
        </button>
        <label className={styles.orbitRange}>
          <span>{timeLabel || '时间'}</span>
          <input ref={rangeRef} type="range" min="0" max="100" step="1" defaultValue={Math.round(renderTime * 100)} onChange={(event) => seek(Number(event.target.value) / 100)} aria-label={timeLabel || '时间进度'} />
        </label>
        <label className={styles.orbitSpeed}>
          <span>速度</span>
          <SpringSelect value={speed} onChange={(event) => setSpeed(Number(event.target.value))} aria-label="动画速度">
            {[.25, .5, 1, 2, 4].map((value) => <option value={value} key={value}>{value}x</option>)}
          </SpringSelect>
        </label>
      </div>
      {selectedBody ? (
        <div className={styles.orbitDetail}>
          <strong>{selectedBody.label}</strong>
          <span>第 {selectedBody.orbit} 轨道 · 周期 {selectedBody.period || 1} 单位</span>
          {selectedBody.detail ? <p>{selectedBody.detail}</p> : null}
        </div>
      ) : null}
    </section>
  )
}
