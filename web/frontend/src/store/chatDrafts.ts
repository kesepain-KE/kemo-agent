import { create } from 'zustand'
import type { AuthStatusResponse, InputAttachment } from '../types/api'
import type { PackageReferenceIntent } from '../api/streamClient'

export interface PendingUploadedFile {
  path: string
  name: string
  size: number
  mimeType?: string
  mediaKind?: 'image' | 'audio' | 'video' | 'file'
  checksumSha256?: string
  unavailable?: boolean
}

export function uploadFromAttachment(item: InputAttachment): PendingUploadedFile {
  const available = item.available && item.scope === 'file_upload' && Boolean(item.relative_path)
  return {
    path: available ? item.relative_path : '',
    name: item.name,
    size: item.size,
    mimeType: item.mime_type,
    mediaKind: item.media_kind,
    checksumSha256: item.checksum_sha256 || undefined,
    ...(!available ? { unavailable: true } : {}),
  }
}

export interface UploadFeedback {
  tone: 'pending' | 'success' | 'error'
  text: string
}

export interface DraftPackageReference {
  key: string
  line: string
  intent: PackageReferenceIntent
}

export interface ChatDraftSnapshot {
  editingSource?: {
    id: string
    integrationId: string
    content: string
    sessionId: string
    remainingRounds: number
    previousDraft: ChatDraftSnapshot
  }
  text: string
  packageReferences: DraftPackageReference[]
  pendingUploads: PendingUploadedFile[]
  uploadFeedback: UploadFeedback | null
  uploading: boolean
}

type ValueUpdater<T> = T | ((current: T) => T)

interface ChatDraftState {
  drafts: Record<string, ChatDraftSnapshot>
  setText: (key: string, value: ValueUpdater<string>) => void
  replaceDraft: (key: string, snapshot: ChatDraftSnapshot) => void
  setMessage: (key: string, text: string, references: DraftPackageReference[]) => void
  setPendingUploads: (key: string, value: ValueUpdater<PendingUploadedFile[]>) => void
  setUploadFeedback: (key: string, value: UploadFeedback | null) => void
  setUploading: (key: string, value: boolean) => void
  moveDraft: (fromKey: string, toKey: string) => void
  clearDraft: (key: string) => void
  clearAll: () => void
}

export const EMPTY_CHAT_DRAFT: ChatDraftSnapshot = Object.freeze({
  text: '',
  packageReferences: [],
  pendingUploads: Object.freeze([]) as unknown as PendingUploadedFile[],
  uploadFeedback: null,
  uploading: false,
})

export function chatDraftKey(user: string, sessionId: string) {
  return JSON.stringify([user, sessionId || '__new__'])
}

function draftFor(state: ChatDraftState, key: string): ChatDraftSnapshot {
  return state.drafts[key] ?? EMPTY_CHAT_DRAFT
}

function updateValue<T>(current: T, value: ValueUpdater<T>): T {
  return typeof value === 'function' ? (value as (current: T) => T)(current) : value
}

export const useChatDraftStore = create<ChatDraftState>((set) => ({
  drafts: {},
  setText: (key, value) => set((state) => {
    const current = draftFor(state, key)
    const text = updateValue(current.text, value)
    if (text === current.text) return state
    const lines = text.split('\n').map(line => line.trim())
    const packageReferences = current.packageReferences.filter(reference => lines.includes(reference.line))
    const drafts = { ...state.drafts }
    delete drafts[key] // Reinsert the most recently edited draft last for bounded restoration.
    drafts[key] = { ...current, text, packageReferences }
    return { drafts }
  }),
  replaceDraft: (key, snapshot) => set(state => ({
    drafts: { ...state.drafts, [key]: snapshot },
  })),
  setMessage: (key, text, packageReferences) => set(state => ({
    drafts: { ...state.drafts, [key]: { ...draftFor(state, key), text, packageReferences } },
  })),
  setPendingUploads: (key, value) => set((state) => {
    const current = draftFor(state, key)
    const pendingUploads = updateValue(current.pendingUploads, value)
    if (pendingUploads === current.pendingUploads) return state
    return { drafts: { ...state.drafts, [key]: { ...current, pendingUploads } } }
  }),
  setUploadFeedback: (key, uploadFeedback) => set((state) => {
    const current = draftFor(state, key)
    if (uploadFeedback === current.uploadFeedback) return state
    return { drafts: { ...state.drafts, [key]: { ...current, uploadFeedback } } }
  }),
  setUploading: (key, uploading) => set((state) => {
    const current = draftFor(state, key)
    if (uploading === current.uploading) return state
    return { drafts: { ...state.drafts, [key]: { ...current, uploading } } }
  }),
  moveDraft: (fromKey, toKey) => set((state) => {
    if (fromKey === toKey || !state.drafts[fromKey]) return state
    const drafts = { ...state.drafts, [toKey]: state.drafts[fromKey] }
    delete drafts[fromKey]
    return { drafts }
  }),
  clearDraft: (key) => set((state) => {
    if (!state.drafts[key]) return state
    const drafts = { ...state.drafts }
    delete drafts[key]
    return { drafts }
  }),
  clearAll: () => set({ drafts: {} }),
}))

export function discardArchivedDrafts(user: string, sessionId?: string) {
  if (!user) return
  if (sessionId) {
    useChatDraftStore.getState().clearDraft(chatDraftKey(user, sessionId))
    return
  }
  const prefix = '[' + JSON.stringify(user) + ','
  useChatDraftStore.setState(({ drafts }) => ({
    drafts: Object.fromEntries(Object.entries(drafts).filter(([key]) =>
      !key.startsWith(prefix) || key === chatDraftKey(user, ''))),
  }))
}

// Tab lifetime only. Never serialize attachment objects, references or edit history.
const storageKey = 'kemo:chat-drafts:v1'
let scope = ''
let flushTimer: ReturnType<typeof setTimeout> | undefined

function flushDrafts() {
  clearTimeout(flushTimer)
  flushTimer = undefined
  const entries = Object.entries(useChatDraftStore.getState().drafts)
    .flatMap(([key, draft]) => {
      const current = draft.editingSource?.previousDraft ?? draft
      return current.text && current.text.length <= 32_768 && !current.packageReferences.length
        && !current.pendingUploads.length && !current.editingSource ? [[key, current.text]] : []
    }).slice(-12)
  try {
    if (!entries.length || !scope) sessionStorage.removeItem(storageKey)
    else sessionStorage.setItem(storageKey, JSON.stringify({ scope, entries }))
  } catch {
    // Quota, blocked storage, or a private browsing policy: memory drafts still work.
    try { sessionStorage.removeItem(storageKey) } catch { /* unavailable */ }
  }
}

export function bindDraftSession(auth: Pick<AuthStatusResponse, 'actor' | 'profile' | 'role' | 'authenticated' | 'enabled'> | null) {
  const next = auth?.authenticated ? JSON.stringify([auth.enabled, auth.actor, auth.role, auth.profile]) : ''
  if (next && next === scope) return
  const drafts: Record<string, ChatDraftSnapshot> = {}
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) ?? 'null')
    if (next && saved?.scope === next && Array.isArray(saved.entries)) {
      for (const [key, text] of saved.entries.slice(-12)) {
        const pair = JSON.parse(key)
        if (Array.isArray(pair) && pair.length === 2 && pair.every(value => typeof value === 'string')
          && typeof text === 'string' && text.length <= 32_768) {
          drafts[key] = { ...EMPTY_CHAT_DRAFT, text, packageReferences: [] }
        }
      }
    }
  } catch { /* Ignore malformed or unavailable local data. */ }
  clearTimeout(flushTimer)
  scope = next
  useChatDraftStore.setState({ drafts })
  flushDrafts()
}

useChatDraftStore.subscribe(({ drafts }, previous) => {
  if (!scope || drafts === previous.drafts) return
  clearTimeout(flushTimer)
  // Removal on send, move or sign-out must beat a subsequent reload.
  if (!Object.keys(drafts).length || Object.keys(previous.drafts).some(key =>
    previous.drafts[key].text && (!drafts[key]?.text || drafts[key].packageReferences.length || drafts[key].pendingUploads.length))) {
    flushDrafts()
  } else {
    flushTimer = setTimeout(flushDrafts, 300)
  }
})
if (typeof window !== 'undefined') window.addEventListener('pagehide', () => {
  if (scope && flushTimer !== undefined) flushDrafts()
})
