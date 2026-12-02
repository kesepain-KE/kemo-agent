import { t as tr } from '../i18n'
import { useEffect, useId, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { createPortal } from 'react-dom'
import styles from './GlobalConfirmDialog.module.css'

export interface GlobalConfirmDialogProps {
  open: boolean
  title: string
  description: ReactNode
  detail?: ReactNode
  detailMode?: 'text' | 'content'
  error?: ReactNode
  icon: ReactNode
  tone?: 'warning' | 'danger'
  confirmLabel: string
  pendingLabel?: string
  cancelLabel?: string
  pending?: boolean
  confirmDisabled?: boolean
  onConfirm: () => void
  onCancel: () => void
}

const focusableSelector = [
  'button:not(:disabled)',
  '[href]',
  'input:not(:disabled)',
  'select:not(:disabled)',
  'textarea:not(:disabled)',
  '[tabindex]:not([tabindex="-1"])',
].join(',')

export function GlobalConfirmDialog({
  open,
  title,
  description,
  detail,
  detailMode = 'text',
  error,
  icon,
  tone = 'warning',
  confirmLabel,
  pendingLabel,
  cancelLabel = tr('取消'),
  pending = false,
  confirmDisabled = false,
  onConfirm,
  onCancel,
}: GlobalConfirmDialogProps) {
  const titleId = useId()
  const descriptionId = useId()
  const dialogRef = useRef<HTMLElement>(null)
  const confirmRef = useRef<HTMLButtonElement>(null)
  const pendingRef = useRef(pending)
  const onCancelRef = useRef(onCancel)
  // 退场动画：open 变 false 后先播放 150ms 淡出，再真正卸载；减弱动效时立即卸载。
  const [rendered, setRendered] = useState(open)
  const [closing, setClosing] = useState(false)

  pendingRef.current = pending
  onCancelRef.current = onCancel

  useEffect(() => {
    if (open) {
      setRendered(true)
      setClosing(false)
      return
    }
    if (!rendered) return
    if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
      setRendered(false)
      return
    }
    setClosing(true)
  }, [open, rendered])

  useEffect(() => {
    if (!closing) return
    const timer = window.setTimeout(() => {
      setRendered(false)
      setClosing(false)
    }, 150)
    return () => window.clearTimeout(timer)
  }, [closing])

  useEffect(() => {
    // open=false 时立即释放滚动锁并归还焦点；视觉退场由 rendered 单独维持。
    if (!open || !rendered || typeof document === 'undefined') return

    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    const frame = requestAnimationFrame(() => confirmRef.current?.focus())

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        if (!pendingRef.current) onCancelRef.current()
        return
      }
      if (event.key !== 'Tab' || !dialogRef.current) return

      const focusable = Array.from(dialogRef.current.querySelectorAll<HTMLElement>(focusableSelector))
        .filter((element) => !element.hasAttribute('disabled'))
      if (focusable.length === 0) {
        event.preventDefault()
        return
      }
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault()
        first.focus()
      }
    }

    document.addEventListener('keydown', handleKeyDown)
    return () => {
      cancelAnimationFrame(frame)
      document.removeEventListener('keydown', handleKeyDown)
      document.body.style.overflow = previousOverflow
      if (previousFocus?.isConnected) previousFocus.focus()
    }
  }, [open, rendered])

  if (!rendered || typeof document === 'undefined') return null

  return createPortal(
    <div
      className={`${styles.overlay} ${closing ? styles.closing : ''}`}
      onMouseDown={(event) => {
        if (event.target === event.currentTarget && !pending && !closing) onCancel()
      }}
    >
      <section
        ref={dialogRef}
        className={`${styles.dialog} ${styles[tone]}`}
        role="alertdialog"
        aria-modal="true"
        aria-hidden={closing || undefined}
        aria-labelledby={titleId}
        aria-describedby={descriptionId}
      >
        <span className={styles.icon}>{icon}</span>
        <div className={styles.copy}>
          <strong id={titleId}>{title}</strong>
          {detail ? <div className={detailMode === 'content' ? styles.detailContent : styles.detail}>{detail}</div> : null}
          <p id={descriptionId}>{description}</p>
        </div>
        {error ? <div className={styles.error} role="alert">{error}</div> : null}
        <footer className={styles.actions}>
          <button type="button" disabled={pending} onClick={onCancel}>{cancelLabel}</button>
          <button ref={confirmRef} type="button" className={styles.confirm} disabled={pending || confirmDisabled} onClick={onConfirm}>
            {pending ? (pendingLabel || confirmLabel) : confirmLabel}
          </button>
        </footer>
      </section>
    </div>,
    document.body,
  )
}
