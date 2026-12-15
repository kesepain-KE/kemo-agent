import { execFileSync } from 'node:child_process'
import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join, relative, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const diff = process.argv.includes('--diff')
const base = process.env.I18N_BASE || 'HEAD'
const untracked = new Set(diff ? execFileSync('git', ['ls-files', '--others', '--exclude-standard', '-z', '--', 'src'],
  { cwd: root, encoding: 'utf8' }).split(String.fromCharCode(0)) : [])
const findings = []
const props = new Set(['title', 'aria-label', 'aria-description', 'placeholder', 'alt', 'ariaLabel', 'confirmLabel', 'cancelLabel', 'description', 'label'])

function inspect(file) {
  const path = relative(root, file).replaceAll('\\', '/')
  const source = ts.createSourceFile(path, readFileSync(file, 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  const rows = []
  function report(node) {
    const value = node.text.trim()
    if (!/[一-龥]/.test(value)) return
    const line = source.getLineAndCharacterOfPosition(node.getStart(source)).line + 1
    rows.push({ line, value })
  }
  function literal(node) {
    if (ts.isStringLiteralLike(node)) report(node)
    else if (ts.isConditionalExpression(node)) { literal(node.whenTrue); literal(node.whenFalse) }
    else if (ts.isBinaryExpression(node)) literal(node.right)
    else if (ts.isTemplateExpression(node)) {
      report(node.head)
      for (const span of node.templateSpans) report(span.literal)
    }
  }
  function visit(node) {
    if (ts.isJsxText(node)) report(node)
    if (ts.isJsxExpression(node) && node.expression && !ts.isJsxAttribute(node.parent)) literal(node.expression)
    if (ts.isJsxAttribute(node) && node.initializer && props.has(node.name.getText())) {
      const tag = node.parent.parent.tagName.getText()
      if (!['SettingRow', 'Toggle', 'ConfigSaveBar'].includes(tag)) {
        const value = ts.isJsxExpression(node.initializer) ? node.initializer.expression : node.initializer
        if (value) literal(value)
      }
    }
    ts.forEachChild(node, visit)
  }
  visit(source)
  if (!rows.length) return
  if (!diff || untracked.has(path)) return findings.push({ path, rows })
  const changes = execFileSync('git', ['diff', '--no-ext-diff', '--unified=0', base, '--', path], { cwd: root, encoding: 'utf8' })
  const ranges = [...changes.matchAll(/^@@ .*?\+(\d+)(?:,(\d+))? @@/gm)].map(([, start, count]) => [Number(start), Number(count ?? 1)])
  const added = rows.filter(row => ranges.some(([start, count]) => row.line >= start && row.line < start + count))
  if (added.length) findings.push({ path, rows: added })
}
function walk(dir, depth) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const file = join(dir, entry.name)
    if (entry.isDirectory() && depth && !['node_modules', '.git', 'test'].includes(entry.name)) walk(file, depth - 1)
    if (entry.isFile() && entry.name.endsWith('.tsx') && !entry.name.endsWith('.test.tsx')) inspect(file)
  }
}
walk(join(root, 'src'), 6)
for (const { path, rows } of findings.sort((a, b) => b.rows.length - a.rows.length)) {
  console.log(path, rows.length)
  if (process.argv.includes('--details')) for (const { line, value } of rows) console.log('  ' + line + ': ' + value)
}
console.log('JSX text and display attributes:', findings.reduce((n, item) => n + item.rows.length, 0))
if (diff && findings.length) process.exitCode = 1
