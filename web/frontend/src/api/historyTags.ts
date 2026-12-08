import { z } from 'zod'
import { ApiError, requestJson } from './transport'

const tag = z.object({ id: z.number().int().positive(), name: z.string() })
const count = z.number().int().nonnegative()
const summary = tag.extend({ archive_count: count })
const listing = z.object({
  user: z.string(), tags: z.array(summary), total: count, offset: count,
  next_offset: count.nullable(), has_more: z.boolean(),
})
const mutation = z.object({ user: z.string(), tag: summary })
const deletion = z.object({ user: z.string(), tag_id: z.number(), deleted: z.literal(true), removed_links: count })
const archiveTags = z.object({
  user: z.string(), source: z.string(), session_id: z.string(), generation: z.string(), tags: z.array(tag),
})
const assignment = archiveTags.extend({ selected: z.boolean() })

export type ArchiveTag = z.infer<typeof tag>
type Archive = Pick<z.infer<typeof archiveTags>, 'source' | 'session_id'>
type AssignmentArchive = Archive & { generation: string }

const base = (user: string) => `/api/users/${encodeURIComponent(user)}`
const tagsPath = (user: string) => `${base(user)}/history/tags`
const json = (method: string, body: object) => ({
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
})

export const isHistoryTagNotFound = (error: unknown) =>
  error instanceof ApiError && error.code === 'history_tag_not_found'

export async function listHistoryTags(user: string, query: string, offset: number, signal?: AbortSignal) {
  const params = new URLSearchParams({ query, limit: '100', offset: String(offset) })
  return listing.parse(await requestJson(`${tagsPath(user)}?${params}`, { signal }))
}

export async function createHistoryTag(user: string, name: string) {
  return mutation.parse(await requestJson(tagsPath(user), json('POST', { name }))).tag
}

export async function renameHistoryTag(user: string, tagId: number, name: string) {
  return mutation.parse(await requestJson(`${tagsPath(user)}/${tagId}`, json('PATCH', { name }))).tag
}

export async function deleteHistoryTag(user: string, tagId: number) {
  return deletion.parse(await requestJson(`${tagsPath(user)}/${tagId}`, { method: 'DELETE' }))
}

export async function getSessionTags(user: string, archive: Archive, signal?: AbortSignal) {
  const path = `${base(user)}/sessions/${encodeURIComponent(archive.session_id)}/tags`
  return archiveTags.parse(await requestJson(`${path}?source=${encodeURIComponent(archive.source)}`, { signal }))
}

export async function setSessionTagAssignment(user: string, archive: AssignmentArchive, tagId: number, selected: boolean) {
  const { source, session_id, generation } = archive
  return assignment.parse(await requestJson(`${tagsPath(user)}/${tagId}/assignment`,
    json('PUT', { source, session_id, generation, selected })))
}
