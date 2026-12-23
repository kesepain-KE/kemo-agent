import { afterEach, describe, expect, it } from 'vitest'
import { bindDraftSession, chatDraftKey, discardArchivedDrafts, useChatDraftStore } from './chatDrafts'

afterEach(() => useChatDraftStore.getState().clearAll())

describe('chat draft store', () => {
  it('按用户和会话隔离草稿', () => {
    const first = chatDraftKey('kesepain', 'session-a')
    const second = chatDraftKey('kesepain', 'session-b')
    const otherUser = chatDraftKey('reviewer', 'session-a')
    const store = useChatDraftStore.getState()

    store.setText(first, '会话 A 草稿')
    store.setPendingUploads(second, [{ path: 'b.txt', name: 'b.txt', size: 1 }])

    expect(useChatDraftStore.getState().drafts[first]?.text).toBe('会话 A 草稿')
    expect(useChatDraftStore.getState().drafts[second]?.pendingUploads).toHaveLength(1)
    expect(useChatDraftStore.getState().drafts[otherUser]).toBeUndefined()
  })

  it('首轮创建真实会话后迁移未发送状态', () => {
    const temporary = chatDraftKey('kesepain', '')
    const committed = chatDraftKey('kesepain', 'web-created')
    const store = useChatDraftStore.getState()
    store.setText(temporary, '运行中追加的草稿')
    store.setPendingUploads(temporary, [{ path: 'later.png', name: 'later.png', size: 12 }])

    store.moveDraft(temporary, committed)

    expect(useChatDraftStore.getState().drafts[temporary]).toBeUndefined()
    expect(useChatDraftStore.getState().drafts[committed]).toEqual(expect.objectContaining({
      text: '运行中追加的草稿',
      pendingUploads: [{ path: 'later.png', name: 'later.png', size: 12 }],
    }))
  })
})

it('只恢复同一登录身份的纯文本，发送和退出立即撤销恢复副本', () => {
  const auth = { enabled: true, authenticated: true, actor: 'alice' }
  const store = useChatDraftStore.getState()
  const key = chatDraftKey('alice', 'a')
  const other = chatDraftKey('alice', 'b')
  bindDraftSession(auth)
  store.setText(key, 'unfinished')
  store.setText(other, 'attachment draft')
  store.setPendingUploads(other, [{ name: 'secret.txt', path: 'secret.txt', size: 1 }])
  window.dispatchEvent(new Event('pagehide'))
  const saved = sessionStorage.getItem('kemo:chat-drafts:v1')!
  expect(saved).toContain('unfinished')
  expect(saved).not.toContain('attachment draft')
  expect(saved).not.toContain('secret.txt')
  bindDraftSession(null)
  expect(sessionStorage.getItem('kemo:chat-drafts:v1')).toBeNull()
  sessionStorage.setItem('kemo:chat-drafts:v1', saved)
  bindDraftSession(auth)
  expect(useChatDraftStore.getState().drafts[key]?.text).toBe('unfinished')
  store.clearDraft(key)
  expect(sessionStorage.getItem('kemo:chat-drafts:v1')).toBeNull()
  sessionStorage.setItem('kemo:chat-drafts:v1', saved)
  bindDraftSession({ ...auth, actor: 'bob' })
  expect(useChatDraftStore.getState().drafts[key]).toBeUndefined()
  bindDraftSession(null)
})


it('只保留最近编辑的十二份；删除会话不影响空白新会话和其他用户', () => {
  bindDraftSession({ enabled: true, authenticated: true, actor: 'alice' })
  const store = useChatDraftStore.getState()
  for (let i = 0; i < 14; i++) store.setText(chatDraftKey('alice', String(i)), 'old ' + i)
  store.setText(chatDraftKey('alice', '0'), 'last edit')
  store.setText(chatDraftKey('alice', ''), 'new conversation')
  store.setText(chatDraftKey('bob', '0'), 'another user')
  window.dispatchEvent(new Event('pagehide'))
  const entries = () => JSON.parse(sessionStorage.getItem('kemo:chat-drafts:v1')!).entries
  expect(entries()).toHaveLength(12)
  expect(entries()).toContainEqual([chatDraftKey('alice', '0'), 'last edit'])
  discardArchivedDrafts('alice', '0')
  expect(entries()).not.toContainEqual([chatDraftKey('alice', '0'), 'last edit'])
  discardArchivedDrafts('alice')
  expect(entries()).toEqual([[chatDraftKey('alice', ''), 'new conversation'], [chatDraftKey('bob', '0'), 'another user']])
  bindDraftSession(null)
})
