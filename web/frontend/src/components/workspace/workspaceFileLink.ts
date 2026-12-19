import { createContext } from 'react'
import * as api from '../../api/client'
import type { FileArea } from '../../reference/FilePreview'
import { workspaceFilePath } from '../../utils/filePath'

export const WorkspaceUser = createContext('')

export type WorkspaceFile =
  | { area: FileArea; path: string }
  | { area: 'knowledge'; scope: string; path: string }
  | { area: 'message'; module: string; root: string; path: string }

export type WorkspaceSource = {
  previewUrl: string
  downloadUrl: string
  workspacePath: string
  base?: WorkspaceFile
  nativeMedia?: boolean
}

export type DocumentLinks = {
  user: string
  base?: WorkspaceFile
  onOpen?: (file: WorkspaceFile) => boolean
}
export const DocumentLinksContext = createContext<DocumentLinks | null>(null)

type Link = WorkspaceFile & { download?: true; hash?: string }

function resolvePath(parent: string[], relative: string): string | null {
  if (/[:\\\x00-\x1f\x7f]/.test(relative)) return null
  for (const part of relative.split('/')) {
    if (!part) return null
    if (part === '.') continue
    if (part === '..') {
      if (!parent.pop()) return null
    } else parent.push(part)
  }
  return parent.join('/') || null
}

// undefined: ordinary web link. null: recognized file reference, but unsafe or invalid.
// Resolve before the browser folds ".." into the SPA route. Decode each component once.
export function workspaceFileLink(user: string, href: string, base?: WorkspaceFile): Link | null | undefined {
  if (!user || !href || /^(?:[?#]|[\\/]{2})/.test(href)) return
  try {
    if (/^[a-z][a-z0-9+.-]*:/i.test(href)) {
      if (!/^https?:\/\//i.test(href)) return
      const url = new URL(href)
      if (url.origin !== window.location.origin || url.username || url.password) return
      href = href.replace(/^https?:\/\/[^/?#]*/i, '') || '/'
    }
    const [raw, query, hash] = /^([^?#]*)(?:\?([^#]*))?(#.*)?$/.exec(href)!.slice(1)
    const suffix = hash ? { hash } : {}
    const apiPath = raw.startsWith('/') ? raw : '/' + raw
    const endpoint = /^\/api\/users\/([^/]+)\/(files|knowledge)\/([^/]+)\/(preview|download|document)$/.exec(apiPath)
    if (endpoint || /^\/api\/tmp\/(preview|download)$/.test(apiPath)) {
      if (endpoint && decodeURIComponent(endpoint[1]) !== user) return null
      const paths = new URLSearchParams(query).getAll('path')
      if (paths.length !== 1 || !paths[0] || /[:\\\x00-\x1f\x7f]/.test(paths[0])
        || paths[0].split('/').some(part => !part || part === '.' || part === '..')) return null
      const info = { path: paths[0], ...suffix, ...(apiPath.endsWith('/download') ? { download: true as const } : {}) }
      if (!endpoint) return { area: 'tmp', ...info }
      const area = endpoint[3]
      if (endpoint[2] === 'knowledge') return /^(user|shared|global)$/.test(area) ? { area: 'knowledge', scope: area, ...info } : null
      return area === 'download' || area === 'file_upload' ? { area, ...info } : null
    }
    if (raw.startsWith('/api/')) return
    const decoded = decodeURIComponent(raw).replace(/\\/g, '/')
    if (decoded.startsWith('//') || (!raw.startsWith('/') && decoded.startsWith('/'))) return null
    if (base && !decoded.startsWith('/')) {
      const path = resolvePath(base.path.split('/').slice(0, -1), decoded)
      return path ? { ...base, path, ...suffix } : null
    }
    const local = decoded.replace(/^(?:\/|(?:\.\/)+)/, '')
    const owned = /^(?:users\/([^/]+)\/)?(download|file_upload|knowledge|tmp)\/(.+)$/.exec(local)
    if (!owned) return
    const [, owner, area, tail] = owned
    if (owner && (owner !== user || area === 'tmp')) return null
    if (area === 'knowledge') {
      const scoped = !owner && /^(share|shared|global|user)\/(.+)$/.exec(tail)
      const path = resolvePath([], scoped ? scoped[2] : tail)
      const scope = scoped ? (scoped[1] === 'share' ? 'shared' : scoped[1]) : 'user'
      return path ? { area, scope, path, ...suffix } : null
    }
    const path = resolvePath([], tail)
    return path ? { area: area as FileArea, path, ...suffix } : null
  } catch {
    return null
  }
}

export function workspaceFileSource(user: string, file: WorkspaceFile): WorkspaceSource {
  const { area, path } = file
  if (area === 'message') {
    return {
      base: file,
      previewUrl: api.messageFilePreviewUrl(user, file.module, path),
      downloadUrl: api.messageFileDownloadUrl(user, file.module, path),
      workspacePath: file.root + '/' + path,
    }
  }
  if (area === 'knowledge') {
    const root = file.scope === 'user' ? 'users/' + user + '/knowledge'
      : file.scope === 'shared' ? 'knowledge/share' : 'knowledge/global'
    return {
      base: { area, scope: file.scope, path },
      previewUrl: api.getKnowledgeFilePreviewUrl(user, file.scope, path),
      downloadUrl: api.getKnowledgeFileDownloadUrl(user, file.scope, path),
      workspacePath: root + '/' + path,
    }
  }
  return {
    base: { area, path },
    previewUrl: area === 'tmp' ? api.getTmpFilePreviewUrl(path) : api.getUserFilePreviewUrl(user, area, path),
    downloadUrl: area === 'tmp' ? api.getTmpFileDownloadUrl(path) : api.getUserFileDownloadUrl(user, area, path),
    workspacePath: workspaceFilePath(user, area, path),
  }
}
