import { createInstance } from 'i18next'
import { languages, type Language } from './locales'

const i18n = createInstance()
void i18n.init({
  resources: { 'zh-CN': { translation: {} } },
  lng: 'zh-CN',
  fallbackLng: 'zh-CN',
  supportedLngs: languages.map(({ code }) => code),
  load: 'currentOnly',
  initAsync: false,
  keySeparator: false,
  nsSeparator: false,
  returnNull: false,
  returnEmptyString: false,
  interpolation: { prefix: '{', suffix: '}', escapeValue: false },
})

export function hasMessages(language: Language) {
  return language === 'zh-CN' || i18n.hasResourceBundle(language, 'translation')
}

export async function loadMessages(language: Language) {
  if (hasMessages(language)) return
  const { messages } = await import('./catalogs')
  if (hasMessages(language)) return
  const column = languages.findIndex(item => item.code === language) - 1
  i18n.addResourceBundle(language, 'translation', Object.fromEntries(
    [...messages].map(([source, translations]) => [source, translations[column]]),
  ))
}

/** Explicit UI text lookup, not DOM traversal or user-content machine translation. */
export function translate(source: string, language: Language, values: Record<string, string | number> = {}) {
  return i18n.t(source, { ...values, lng: language, defaultValue: source })
}
