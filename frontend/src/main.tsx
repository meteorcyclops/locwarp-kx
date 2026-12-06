import React from 'react'
import ReactDOM from 'react-dom/client'
import 'leaflet/dist/leaflet.css'
import App from './App'
import './styles.css'
import './navigation.css'
import { I18nProvider } from './i18n'
import { installIdleAnimationPause } from './utils/idleAnimations'

installIdleAnimationPause()

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <I18nProvider>
      <App />
    </I18nProvider>
  </React.StrictMode>
)
