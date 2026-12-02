import { useEffect, useState } from 'react'
import { errorMessage } from './http'

export function useApiData<T>(load: (signal: AbortSignal) => Promise<T>) {
  const [result, setResult] = useState<{ load: typeof load; data?: T; error?: string }>()
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal)
      .then((data) => { if (!controller.signal.aborted) setResult({ load, data }) })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setResult({ load, error: errorMessage(error) })
      })
    return () => controller.abort()
  }, [load, revision])

  return {
    data: result?.load === load ? result.data : undefined,
    error: result?.load === load ? result.error : undefined,
    reload: () => {
      setResult(undefined)
      setRevision((version) => version + 1)
    },
  }
}
