import { useContext } from 'react'
import type { Components } from 'react-markdown'
import { openWorkspacePath } from '../../store/workspace'
import { fileKind } from '../../utils/fileKind'
import { DocumentLinksContext, WorkspaceUser, workspaceFileLink, workspaceFileSource } from './workspaceFileLink'

export function useWorkspaceLink(href?: string) {
  const context = useContext(DocumentLinksContext)
  const currentUser = useContext(WorkspaceUser)
  const user = context?.user || currentUser
  const target = href ? workspaceFileLink(user, href, context?.base) : undefined
  if (!target) return target
  const { path, area } = target
  const name = path.split('/').at(-1)!
  const source = workspaceFileSource(user, target)
  const kind = fileKind({ name, extension: '' })
  const open = () => {
    if (context?.onOpen?.(target)) return
    openWorkspacePath(user, area === 'knowledge' || area === 'message' ? source : area, path, name)
  }
  return { ...source, name, kind, open, download: target.download, hash: target.hash || '' }
}

export const WorkspaceAnchor: NonNullable<Components['a']> = function WorkspaceAnchor({ node: _node, href, children, ...props }) {
  const link = useWorkspaceLink(href)
  if (!href || link === null) return <span>{children}</span>
  if (!link) {
    const external = /^(https?:|mailto:|\/\/)/i.test(href)
    return <a {...props} href={href} target={external ? '_blank' : undefined}
      rel={external ? 'noopener noreferrer' : undefined}>{children}</a>
  }
  if (link.download || link.kind === 'file') {
    return <a {...props} href={link.downloadUrl} download={link.name}>{children}</a>
  }
  return <a {...props} href={link.previewUrl + link.hash} onClick={event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return
    event.preventDefault()
    link.open()
  }}>{children}</a>
}
