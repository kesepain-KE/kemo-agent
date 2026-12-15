import { expect, it } from 'vitest'
import { useUiStore } from '../store/ui'
import { hasMessages, loadMessages, translate } from './resources'

it('does not apply late translations to the next user', async () => {
  const ui = useUiStore.getState()
  expect(hasMessages('fr')).toBe(false)
  ui.setLanguage('fr', 'alice')
  ui.activateLanguage('bob')
  await loadMessages('fr')
  expect(translate('保存', 'fr')).toBe('Enregistrer')
  expect(useUiStore.getState()).toMatchObject({ language: 'zh-CN', languageUser: 'bob' })
  expect(document.documentElement.lang).toBe('zh-CN')
  localStorage.removeItem('kemo-language:alice')
})
