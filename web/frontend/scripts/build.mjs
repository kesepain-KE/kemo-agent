import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { mkdtempSync, mkdirSync, rmSync } from 'node:fs'
import { resolve } from 'node:path'

const root = resolve('../..')
const tmp = resolve(root, 'tmp')
mkdirSync(tmp, { recursive: true })
const stage = mkdtempSync(resolve(tmp, 'web-build-'))
const python = process.env.KEMO_BUILD_PYTHON || (process.platform === 'win32' ? 'python' : 'python3')
const manifest = (...args) => execFileSync(python, ['-B', resolve(root, 'web/web_build.py'), stage, ...args], { stdio: 'inherit' })
let published = false
try {
  process.env.KEMO_BUILD_STAGE = stage
  manifest('start')
  execFileSync(process.execPath, ['scripts/build-module-uis.mjs'], { stdio: 'inherit' })
  const vite = fileURLToPath(new URL('../node_modules/vite/bin/vite.js', import.meta.url))
  execFileSync(process.execPath, [vite, 'build', '--emptyOutDir', '--outDir', resolve(stage, 'web/frontend/dist')], { stdio: 'inherit' })
  execFileSync(process.execPath, ['scripts/check-ui-entry.mjs', '--dist'], { stdio: 'inherit' })
  manifest('publish', process.version)
  published = true
} finally {
  if (published) rmSync(stage, { recursive: true })
  else console.error('Build stopped; staging directory retained:', stage)
}
