import type { TaskCleanupCategory } from '../types/api/taskTypes'
export const LABELS: Record<TaskCleanupCategory, string>
export function cleanupTasks(category: TaskCleanupCategory, reset: () => void): Promise<void>
