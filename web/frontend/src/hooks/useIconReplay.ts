import { useEffect, useRef, useState } from 'react'

export function useIconReplay() {
  const [iconKey, setIconKey] = useState(0)
  const [playing, setPlaying] = useState(false)
  const timer = useRef<number>(undefined)
  useEffect(() => () => window.clearTimeout(timer.current), [])

  const replay = () => {
    setIconKey(key => key + 1)
    setPlaying(true)
    window.clearTimeout(timer.current)
    timer.current = window.setTimeout(() => setPlaying(false), 760)
  }

  return { iconKey, playing, replay }
}
