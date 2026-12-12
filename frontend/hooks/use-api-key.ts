"use client"

import { useCallback, useSyncExternalStore } from "react"

type ApiKeyListener = () => void

class ApiKeyManager {
  private listeners: Set<ApiKeyListener> = new Set()

  subscribe(listener: ApiKeyListener) {
    this.listeners.add(listener)
    return () => this.listeners.delete(listener)
  }

  notify() {
    this.listeners.forEach((listener) => listener())
  }

  getApiKey(): string | null {
    if (typeof window === "undefined") return null
    return localStorage.getItem("OPENAI_API_KEY")
  }

  setApiKey(key: string) {
    if (typeof window === "undefined") return
    localStorage.setItem("OPENAI_API_KEY", key)
    this.notify()
  }

  removeApiKey() {
    if (typeof window === "undefined") return
    localStorage.removeItem("OPENAI_API_KEY")
    this.notify()
  }
}

const apiKeyManager = new ApiKeyManager()

/** 同步本页保存、删除和其他标签页的存储变更，包含清空全部存储。 */
function subscribeApiKey(listener: ApiKeyListener) {
  const unsubscribe = apiKeyManager.subscribe(listener)
  const handleStorageChange = (event: StorageEvent) => {
    if (event.key === "OPENAI_API_KEY" || event.key === null) listener()
  }
  window.addEventListener("storage", handleStorageChange)
  return () => {
    unsubscribe()
    window.removeEventListener("storage", handleStorageChange)
  }
}

/** 服务端不读取浏览器密钥，客户端从同一个存储快照推导可用状态。 */
export function useApiKey() {
  const apiKey = useSyncExternalStore(subscribeApiKey, apiKeyManager.getApiKey, () => null)

  const saveApiKey = useCallback((key: string) => {
    apiKeyManager.setApiKey(key)
  }, [])

  const deleteApiKey = useCallback(() => {
    apiKeyManager.removeApiKey()
  }, [])

  return {
    apiKey,
    hasApiKey: !!apiKey,
    saveApiKey,
    deleteApiKey,
    getApiKey: apiKeyManager.getApiKey,
  }
}

// Export the manager for direct access when needed
export { apiKeyManager }
