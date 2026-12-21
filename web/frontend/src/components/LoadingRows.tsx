export function LoadingRows({ label }: { label: string }) {
  return <div className="loading-rows" role="progressbar" aria-label={label}>
    <span>{label}</span>
    <div aria-hidden="true">
      <div className="skeleton" /><div className="skeleton" /><div className="skeleton" />
    </div>
  </div>
}
