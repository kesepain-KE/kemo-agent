import { useUiStore } from '../store/ui'
import { translate } from './resources'

export { translate, loadMessages } from './resources'
export { languages, normalizeLanguage, type Language } from './locales'

export function t(source: string, values?: Record<string, string | number>) {
  return translate(source, useUiStore.getState().language, values)
}

/** Subscribe without remounting the conversation or losing form drafts. */
export function useLanguage() {
  return useUiStore((state) => state.language)
}
