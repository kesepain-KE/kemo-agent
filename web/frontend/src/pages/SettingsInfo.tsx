import type { ReactNode } from 'react'
import { t as tr } from '../i18n'
import { KemoIcon } from '../reference/ReferenceIcon'

export function InfoPortrait({ src, alt, avatar = false }: { src: string; alt: string; avatar?: boolean }) {
  return <img
    className={avatar ? 'settings-info-portrait is-avatar' : 'settings-info-portrait'}
    src={src}
    alt={alt}
    width={126}
    height={126}
    referrerPolicy="no-referrer"
  />
}

export function InfoSection({ title, children }: { title: string; children: ReactNode }) {
  return <section className="setting-section settings-info">
    <div className="setting-section-head"><h2>{tr(title)}</h2></div>
    {children}
  </section>
}

export function ProjectLink({ href, children }: { href: string; children: ReactNode }) {
  return <a className="settings-info-link" href={href} target="_blank" rel="noopener noreferrer">
    {children}<KemoIcon name="externalLink" size={14} />
  </a>
}

export function InfoRow({ label, children }: { label: string; children: ReactNode }) {
  return <div className="setting-row settings-info-row"><strong>{tr(label)}</strong><span>{children}</span></div>
}
