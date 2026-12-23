import { uploadUserFile } from '../api/client'
import type { PendingUploadedFile } from '../store/chatDrafts'

// Keep selection order even when the three concurrent uploads finish out of order.
export async function uploadBatch(uploadUser: string, accepted: File[]) {
  const results: Array<PendingUploadedFile | Error | undefined> = new Array(accepted.length)
  let cursor = 0
  const worker = async () => {
    while (cursor < accepted.length) {
      const index = cursor
      cursor += 1
      const file = accepted[index]
      try {
        const result = await uploadUserFile(uploadUser, 'file_upload', file.name, file)
        const path = result.path || file.name
        results[index] = {
          path,
          name: path.split('/').at(-1) || file.name,
          size: result.size ?? file.size,
          mimeType: result.mime_type || file.type || 'application/octet-stream',
          mediaKind: result.media_kind || (file.type.startsWith('image/')
            ? 'image'
            : file.type.startsWith('audio/')
              ? 'audio'
              : file.type.startsWith('video/')
                ? 'video'
                : 'file'),
          checksumSha256: result.checksum_sha256,
        }
      } catch (error) {
        results[index] = error instanceof Error ? error : new Error('上传失败')
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(3, accepted.length) }, () => worker()))
  const uploaded = results.filter((item): item is PendingUploadedFile => Boolean(item) && !(item instanceof Error))
  const failures = results.filter((item): item is Error => item instanceof Error)
  return { uploaded, failures }
}
