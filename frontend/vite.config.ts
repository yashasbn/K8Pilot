import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig(({ mode }) => {
  const { K8PILOT_BACKEND_URL = 'http://127.0.0.1:8000', K8PILOT_API_TOKEN } = loadEnv(mode, '.', '')
  return {
    plugins: [react()],
    build: {
      rollupOptions: {
        output: {
          onlyExplicitManualChunks: true,
          manualChunks(id, { getModuleInfo }) {
            const languageFile = /[/\\]refractor[/\\]lang[/\\][^/\\]+\.js$/
            if (languageFile.test(id)) {
              const hasLanguageDependencies = getModuleInfo(id)?.importedIds.some((dependency) => languageFile.test(dependency))
              return hasLanguageDependencies ? 'prism-dependent-languages' : 'prism-base-languages'
            }
          },
        },
      },
    },
    server: {
      host: '127.0.0.1',
      port: 5173,
      strictPort: true,
      watch: {
        usePolling: true,
        interval: 500,
      },
      proxy: {
        '/api': {
          target: K8PILOT_BACKEND_URL,
          changeOrigin: true,
          headers: K8PILOT_API_TOKEN ? { Authorization: `Bearer ${K8PILOT_API_TOKEN}` } : undefined,
        },
        '/health': { target: K8PILOT_BACKEND_URL, changeOrigin: true },
      },
    },
  }
})
