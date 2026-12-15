import { beforeAll } from 'vitest'
import { languages, loadMessages } from '../i18n'

beforeAll(async () => {
  await Promise.all(languages.map(({ code }) => loadMessages(code)))
})
