import { useMemo, useState } from 'react'
import { t as tr, useLanguage } from '../../i18n'
import { WidgetHeader, displayValue } from './InlineWidgetPrimitives'
import type { InlineWidgetDefinition } from './inlineWidgetProtocol'
import styles from './InlineWidget.module.css'

export function DataTableWidget({ widget }: { widget: Extract<InlineWidgetDefinition, { component: 'data-table' }> }) {
  useLanguage()
  const { title, description, caption, columns, rows, searchable, page_size: pageSize = 20 } = widget.props
  const [query, setQuery] = useState('')
  const [sort, setSort] = useState<{ key: string; direction: 'asc' | 'desc' } | null>(null)
  const [page, setPage] = useState(0)
  const [visibleKeys, setVisibleKeys] = useState(() => {
    const keys = columns.filter((column) => !column.hidden).map((column) => column.key)
    return new Set(keys.length ? keys : [columns[0].key])
  })
  const visibleColumns = columns.filter((column) => visibleKeys.has(column.key))
  const groups: { label?: string; columns: typeof columns }[] = []
  for (const column of visibleColumns) {
    const last = groups.at(-1)
    if (column.group && last?.label === column.group) last.columns.push(column)
    else groups.push({ label: column.group, columns: [column] })
  }
  const hasGroups = groups.some(({ label }) => label)
  const showColumnPicker = columns.length > 4 || columns.some((column) => column.hidden)
  const filteredRows = useMemo(() => {
    const needle = query.trim().toLocaleLowerCase()
    const filtered = needle
      ? rows.filter((row) => columns.some((column) => displayValue(row[column.key]).toLocaleLowerCase().includes(needle)))
      : rows
    if (!sort) return filtered
    return [...filtered].sort((left, right) => {
      const a = left[sort.key]
      const b = right[sort.key]
      const order = typeof a === 'number' && typeof b === 'number'
        ? a - b
        : displayValue(a).localeCompare(displayValue(b), 'zh-CN', { numeric: true })
      return sort.direction === 'asc' ? order : -order
    })
  }, [columns, query, rows, sort])
  const pageCount = Math.max(1, Math.ceil(filteredRows.length / pageSize))
  const safePage = Math.min(page, pageCount - 1)
  const displayedRows = filteredRows.slice(safePage * pageSize, (safePage + 1) * pageSize)
  const toggleSort = (key: string) => {
    setPage(0)
    setSort((current) => current?.key === key
      ? current.direction === 'asc' ? { key, direction: 'desc' } : null
      : { key, direction: 'asc' })
  }
  const columnHeader = (column: typeof columns[number], rowSpan?: number) => {
    const direction = sort?.key === column.key ? sort.direction : null
    return (
      <th key={column.key} scope="col" rowSpan={rowSpan} style={{ textAlign: column.align || 'left' }}
        aria-sort={direction ? (direction === 'asc' ? 'ascending' : 'descending') : undefined}>
        {column.sortable === false ? column.label : (
          <button type="button" className={styles.sortButton} onClick={() => toggleSort(column.key)}>
            {column.label}{direction ? <span aria-hidden="true">{direction === 'asc' ? ' ↑' : ' ↓'}</span> : null}
          </button>
        )}
      </th>
    )
  }
  return (
    <section className={styles.widget} aria-label={title || caption || '数据表格'}>
      <WidgetHeader title={title} description={description} />
      {(searchable || showColumnPicker) ? (
        <div className={styles.tableTools}>
          {searchable ? (
            <label className={styles.tableSearch}>
              <span>筛选</span>
              <input value={query} onChange={(event) => { setQuery(event.target.value); setPage(0) }} placeholder="搜索当前表格" />
            </label>
          ) : <span />}
          {showColumnPicker ? (
            <details className={styles.columnPicker}>
              <summary>显示列（{visibleColumns.length}/{columns.length}）</summary>
              <div>{columns.map((column) => <label key={column.key}><input type="checkbox" checked={visibleKeys.has(column.key)} onChange={() => setVisibleKeys((current) => {
                const next = new Set(current)
                if (next.has(column.key) && next.size > 1) next.delete(column.key)
                else next.add(column.key)
                return next
              })} />{column.label}</label>)}</div>
            </details>
          ) : null}
        </div>
      ) : null}
      <div className={styles.tableScroll} role="group" aria-label={tr('表格')} tabIndex={0}>
        <table>
          {caption ? <caption>{caption}</caption> : null}
          {hasGroups ? groups.map((group) => <colgroup key={group.columns[0].key} span={group.columns.length} />) : null}
          <thead>
            <tr>{groups.map(({ label, columns: group }) => label
              ? <th key={group[0].key} scope="colgroup" colSpan={group.length} className={styles.groupHeader}>{label}</th>
              : columnHeader(group[0], hasGroups ? 2 : undefined))}</tr>
            {hasGroups ? <tr>{groups.flatMap(({ label, columns: group }) => label ? group.map((column) => columnHeader(column)) : [])}</tr> : null}
          </thead>
          <tbody>
            {displayedRows.map((row, rowIndex) => (
              <tr key={rowIndex}>
                {visibleColumns.map((column) => <td key={column.key} style={{ textAlign: column.align || 'left' }}>{displayValue(row[column.key])}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className={styles.tablePager}>
        <span>共 {filteredRows.length} 行 · 第 {safePage + 1}/{pageCount} 页</span>
        <div><button type="button" disabled={safePage <= 0} onClick={() => setPage((value) => Math.max(0, value - 1))}>{tr("上一页")}</button><button type="button" disabled={safePage >= pageCount - 1} onClick={() => setPage((value) => Math.min(pageCount - 1, value + 1))}>{tr("下一页")}</button></div>
      </div>
    </section>
  )
}
