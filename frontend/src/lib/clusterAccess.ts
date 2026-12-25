import { createContext, useContext } from 'react'

export const ClusterReadOnlyContext = createContext(true)

export function useClusterReadOnly() {
  return useContext(ClusterReadOnlyContext)
}
