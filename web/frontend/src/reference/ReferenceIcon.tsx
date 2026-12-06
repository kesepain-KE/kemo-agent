import { iconDefinition } from './icons.js'

interface KemoIconProps {
  name: string
  size?: number
  className?: string
  label?: string
  filled?: boolean
}

export function KemoIcon({ name, size = 16, className, label, filled }: KemoIconProps) {
  const { body, motion } = iconDefinition(name)
  return <svg
    className={['ki-icon', motion, className].filter(Boolean).join(' ')}
    width={size} height={size} viewBox="0 0 24 24"
    fill="none" stroke="currentColor" strokeWidth="var(--icon-stroke)"
    strokeLinecap="round" strokeLinejoin="round"
    aria-hidden={label ? undefined : true} role={label ? 'img' : undefined} aria-label={label}
    data-icon-filled={filled || undefined}
    dangerouslySetInnerHTML={{ __html: body }}
  />
}

export function ReferenceIcon({ name, small = false }: { name: string; small?: boolean }) {
  return <span aria-hidden="true"><KemoIcon name={name} className={small ? 'icon icon-sm' : 'icon'} /></span>
}
