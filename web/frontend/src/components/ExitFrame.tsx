import { memo, type ReactNode } from 'react'

// 关闭时业务状态可以立即重置，退出中的内容仍保持关前的筛选、滚动位置和轮廓。
export const ExitFrame = memo(({ children }: { children: ReactNode; exiting: boolean }) => <>{children}</>,
  (_, next) => next.exiting)
