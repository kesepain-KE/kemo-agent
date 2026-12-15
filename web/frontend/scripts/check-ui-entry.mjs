import { existsSync, readFileSync, readdirSync } from 'node:fs'
import { gzipSync } from 'node:zlib'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const businessPages = {
  tasks: 'TasksPage', knowledge: 'KnowledgePage', memory: 'MemoryPage',
  agents: 'AgentsPage', skills: 'SkillsPage', sense: 'SensePage',
  expand: 'ExpandPage', messages: 'MessagesPage', status: 'RuntimeStatusPage',
  runtime: 'RuntimeModulesPage',
}
const failures = []
const router = readFileSync(join(root, 'src/router.tsx'), 'utf8')
for (const [route, name] of Object.entries(businessPages)) {
  const line = router.split('\n').find(line => line.includes(`path: '${route}'`))
  const current = route === 'runtime' ? './reference/runtimeModules' : route === 'messages' ? './module-workspace/MessageWorkbench'
    : ['sense', 'expand'].includes(route) ? './module-workspace/ModuleWorkbench' : './reference/ReferencePage'
  if (!line?.includes(`import('${current}')`)) {
    failures.push(`${route}: production must load the current ${current}`)
  }
  for (const suffix of ['.tsx', '.module.css']) {
    if (existsSync(join(root, `src/pages/${name}${suffix}`))) {
      failures.push(`obsolete duplicate must not be restored: src/pages/${name}${suffix}`)
    }
  }
}
for (const path of [
  'src/reference/FilesPage.tsx', 'src/pages/FilesPage.module.css',
  'src/pages/filesPageSupport.tsx', 'src/pages/TasksPageTheme.module.css',
  'src/pages/RuntimeLogsPanel.tsx', 'src/pages/RuntimeLogsPanel.module.css',
  'src/pages/ImportantMemoryStatus.tsx', 'src/styles/app.css', 'src/styles/prototype.css',
]) {
  if (existsSync(join(root, path))) failures.push(`obsolete UI must not be restored: ${path}`)
}
const reference = join(root, 'src/reference/ReferencePage.tsx')
if (existsSync(reference)) {
  const source = readFileSync(reference, 'utf8')
  if (/MutationObserver|createRoot\s*\(|replaceChildren\s*\(\s*renderReferencePage/.test(source)) {
    failures.push('ReferencePage must not replace whole pages or manage separate React roots')
  }
}
const main = readFileSync(join(root, 'src/main.tsx'), 'utf8')
if (!main.includes("import './reference/styles/index.css'")) failures.push('main must use current UI styles')
if (!router.includes("import('./pages/FilesPage')")) failures.push('files must use the current FilesPage')
const marketRoute = router.split('\n').find(line => line.includes("path: 'store/:section?'"))
if (!marketRoute?.includes("import('./market/StorePage')")) failures.push('store: production must load the current market UI')
for (const name of ['ChatPage', 'ProfilePage', 'SettingsPage']) {
  if (!router.includes(`import('./pages/${name}')`)) failures.push(`shared current page lost: ${name}`)
}
if (process.argv.includes('--dist')) {
  const output = process.env.KEMO_BUILD_STAGE || resolve(root, '../..')
  const dist = process.env.KEMO_BUILD_STAGE ? join(output, 'web/frontend/dist') : join(root, 'dist')
  if (!existsSync(join(dist, 'index.html'))) failures.push('dist/index.html is missing')
  const assets = existsSync(join(dist, 'assets')) ? readdirSync(join(dist, 'assets')) : []
  for (const name of Object.values(businessPages)) {
    if (assets.some(asset => asset.startsWith(`${name}-`) && /\.(js|css)$/.test(asset))) {
      failures.push(`obsolete page remains in build: ${name}`)
    }
  }
  if (!assets.some(asset => /^ReferencePage-.*\.js$/.test(asset))) failures.push('current ReferencePage chunk is missing')
  if (!assets.some(asset => /^ModuleWorkbench-.*\.js$/.test(asset))) failures.push('module workbench chunk is missing')
  if (!assets.some(asset => /^MessageWorkbench-.*\.js$/.test(asset))) failures.push('message workbench chunk is missing')
  if (!assets.some(asset => /^StorePage-.*\.js$/.test(asset))) failures.push('capability market chunk is missing')
  for (const file of ['kemo-market-template.zip', 'kemo-index-template.json', 'kemo-index-market.jpg', 'kemo-index-market.ico',
    'kemo-index-market.LICENSE.txt']) {
    if (!existsSync(join(dist, 'market', file))) failures.push(`capability market asset is missing: ${file}`)
  }

  const html = existsSync(join(dist, 'index.html')) ? readFileSync(join(dist, 'index.html'), 'utf8') : ''
  if (/assets\/(?:mermaid|vendor-pdf|elk-|cytoscape)/.test(html)) failures.push('diagram and PDF engines must stay lazy')
  let initial = 0
  let largestAsync = 0
  for (const name of assets.filter(name => /\.m?js$/.test(name))) {
    const bytes = gzipSync(readFileSync(join(dist, 'assets', name))).length
    if (html.includes('/assets/' + name)) initial += bytes
    else largestAsync = Math.max(largestAsync, bytes)
  }
  console.log('JavaScript gzip bytes: entry + preload ' + initial + ', largest async chunk ' + largestAsync)
  if (initial > 350_000) failures.push('entry JavaScript including preloads exceeds 350 kB gzip')
  if (largestAsync > 500_000) failures.push('async JavaScript chunk exceeds 500 kB gzip')
  const bridgeIndex = resolve(output, 'expand/global/kemo_bridge/ui/dist/index.html')
  if (!existsSync(bridgeIndex)) {
    failures.push('Kemo Bridge UI dist/index.html is missing')
  } else {
    const html = readFileSync(bridgeIndex)
    if (html.includes('<!-- bridge-admin -->')) failures.push('Kemo Bridge UI dist/index.html still contains <!-- bridge-admin -->')
    if (html.length < 5000) failures.push('Kemo Bridge UI dist/index.html is smaller than 5000 bytes')
  }
}
if (failures.length) {
  console.error(`Current UI guard failed:\n${failures.map(message => `- ${message}`).join('\n')}`)
  process.exitCode = 1
} else {
  console.log(`Current UI guard passed: ${Object.keys(businessPages).length} current business routes; no obsolete duplicate UI${process.argv.includes('--dist') ? ' or build chunks' : ''}.`)
}
