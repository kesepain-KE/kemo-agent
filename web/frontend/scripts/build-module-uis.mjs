import { build } from 'vite'
import { copyFile, mkdir, readFile, writeFile } from 'node:fs/promises'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '../../..')
// The Bridge host workspace uses unbundled assets with a host-injected SDK.
const bridge = resolve(root, 'expand/global/kemo_bridge/ui')
const output = process.env.KEMO_BUILD_STAGE || root
const dist = resolve(output, 'expand/global/kemo_bridge/ui/dist')
const readHtml = async path => (await readFile(resolve(bridge, path), 'utf8')).replace(/\r\n?/g, '\n')
const index = await readHtml('index.html')
const admin = await readHtml('admin/index.html')
await mkdir(dist, { recursive: true })
await writeFile(resolve(dist, 'index.html'), index.replaceAll('<!-- bridge-admin -->', () => admin), 'utf8')
for (const [source, name] of [
  ['src/main.js', 'main.js'], ['src/style.css', 'style.css'],
  ['admin/admin.js', 'admin.js'], ['admin/style.css', 'admin.css'],
]) {
  await copyFile(resolve(bridge, source), resolve(dist, name))
}

for (const relative of ['expand/global/kemo_gateway_status/ui', 'expand/global/kemo_graph/ui', 'template/sense-web/ui']) {
  await build({
    configFile: false, root: resolve(root, relative), base: './',
    build: {
      target: 'es2022', outDir: resolve(output, relative, 'dist'), emptyOutDir: true,
      rollupOptions: {
        external: ['/__kemo_bridge__'],
        output: { paths: { '/__kemo_bridge__': '../__kemo__/bridge.js' } },
      },
    },
  })
}
