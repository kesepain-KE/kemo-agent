import { Navigate, useLocation } from 'react-router-dom'

export function RuntimeRedirect() {
  const { search, hash } = useLocation()
  return <Navigate replace to={{ pathname: '/agents', search, hash }} />
}
