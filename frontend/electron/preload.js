const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('electronAPI', {
  platform: process.platform,
  runtimeVersions: {
    electron: process.versions.electron || '',
    chromium: process.versions.chrome || '',
    node: process.versions.node || '',
    platform: process.platform,
    arch: process.arch,
  },
  locatePc: () => ipcRenderer.invoke('locate-pc'),
  getRenderMode: () => ipcRenderer.invoke('get-render-mode'),
  setRenderMode: (mode) => ipcRenderer.invoke('set-render-mode', mode),
  relaunchApp: () => ipcRenderer.invoke('relaunch-app'),
  restartBackend: () => ipcRenderer.invoke('restart-backend'),
  getDesktopApiConfig: () => ipcRenderer.sendSync('get-desktop-api-config'),
  getNetworkContext: () => ipcRenderer.invoke('get-network-context'),
  notifyMushroomHit: (payload) => ipcRenderer.invoke('mushrooms:notify-hit', payload),
  notifyStop: (payload) => ipcRenderer.invoke('locwarp:notify-stop', payload),
  getLastUnexpectedBackendExit: () => ipcRenderer.invoke('backend:last-unexpected-exit'),
  onBackendExited: (callback) => {
    const listener = (_event, payload) => callback(payload)
    ipcRenderer.on('backend:exited', listener)
    return () => ipcRenderer.removeListener('backend:exited', listener)
  },
  onNetworkContextChanged: (callback) => {
    const listener = (_event, payload) => callback(payload)
    ipcRenderer.on('network-context-changed', listener)
    return () => ipcRenderer.removeListener('network-context-changed', listener)
  },
  gpsWatch: {
    selectRegion: () => ipcRenderer.invoke('gps-watch:select-region'),
    start: (region) => ipcRenderer.invoke('gps-watch:start', region),
    stop: () => ipcRenderer.invoke('gps-watch:stop'),
    status: () => ipcRenderer.invoke('gps-watch:status'),
    updateStatus: (status) => ipcRenderer.invoke('gps-watch:update-status', status),
    showMain: () => ipcRenderer.invoke('gps-watch:show-main'),
    onEvent: (callback) => {
      const listener = (_event, payload) => callback(payload)
      ipcRenderer.on('gps-watch:event', listener)
      return () => ipcRenderer.removeListener('gps-watch:event', listener)
    },
  },
  clipboard: {
    readText: () => ipcRenderer.invoke('clipboard:readText'),
    writeText: (text) => ipcRenderer.invoke('clipboard:writeText', text),
  },
})
