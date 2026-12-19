import type { FileListEntry } from '../types/api'

export const OFFICE = new Set(['doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'odt', 'ods', 'odp', 'rtf'])
const TEXT = new Set(['txt', 'md', 'markdown', 'json', 'jsonl', 'ndjson', 'csv', 'tsv', 'log',
  'py', 'js', 'jsx', 'ts', 'tsx', 'css', 'html', 'yaml', 'yml', 'toml', 'xml', 'ini', 'cfg',
  'sh', 'ps1', 'bat', 'sql', 'c', 'cpp', 'h', 'java', 'rs', 'go'])
export const fileExtension = (file: Pick<FileListEntry, 'name' | 'extension'>) =>
  (file.extension || file.name.split('.').pop() || '').toLowerCase().replace(/^\./, '')

export function fileKind(file: Pick<FileListEntry, 'name' | 'extension'>) {
  const ext = fileExtension(file)
  if (['jpg', 'jpeg', 'png', 'gif', 'webp', 'avif', 'bmp', 'ico', 'svg'].includes(ext)) return 'image'
  if (['mp3', 'wav', 'ogg', 'm4a', 'aac', 'flac', 'opus', 'weba'].includes(ext)) return 'audio'
  if (['mp4', 'webm', 'ogv', 'mov', 'm4v'].includes(ext)) return 'video'
  if (OFFICE.has(ext) || ext === 'pdf') return 'document'
  if (TEXT.has(ext)) return 'text'
  return 'file'
}
