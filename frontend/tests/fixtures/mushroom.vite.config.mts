import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { fileURLToPath } from 'node:url'
export default defineConfig({ base: './', plugins: [react()], build: {
  rolldownOptions: { input: fileURLToPath(new URL('./mushroomPreview.html', import.meta.url)) },
} })
