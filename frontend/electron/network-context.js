const ipv4ToInt = (address) => {
  const parts = String(address || '').split('.').map(Number)
  if (parts.length !== 4 || parts.some((part) => !Number.isInteger(part) || part < 0 || part > 255)) return null
  return parts.reduce((value, part) => ((value << 8) | part) >>> 0, 0)
}

const prefixFromNetmask = (netmask) => {
  const value = ipv4ToInt(netmask)
  if (value === null) return null
  let prefix = 0
  let zeroSeen = false
  for (let bit = 31; bit >= 0; bit -= 1) {
    const one = (value & (1 << bit)) !== 0
    if (one && zeroSeen) return null
    if (one) prefix += 1
    else zeroSeen = true
  }
  return prefix
}

const networkAddress = (address, netmask) => {
  const addressValue = ipv4ToInt(address)
  const maskValue = ipv4ToInt(netmask)
  if (addressValue === null || maskValue === null) return null
  const value = (addressValue & maskValue) >>> 0
  return [24, 16, 8, 0].map((shift) => (value >>> shift) & 255).join('.')
}

function buildNetworkContext(interfaces, preferredName, previous = null, now = Date.now()) {
  const candidates = []
  for (const [name, entries] of Object.entries(interfaces || {})) {
    for (const entry of entries || []) {
      if (entry.family !== 'IPv4' || entry.internal || entry.address.startsWith('169.254.')) continue
      candidates.push({ name, entry })
    }
  }
  const selected = candidates.find(({ name }) => name === preferredName) || candidates[0] || null
  const interfaceName = selected?.name || preferredName || null
  const ipv4 = selected?.entry?.address || null
  const cidr = selected ? prefixFromNetmask(selected.entry.netmask) : null
  const subnetBase = selected ? networkAddress(selected.entry.address, selected.entry.netmask) : null
  const subnet = subnetBase && cidr !== null ? `${subnetBase}/${cidr}` : null
  const signature = `${interfaceName || 'none'}|${ipv4 || 'none'}|${subnet || 'none'}`
  return {
    signature,
    interfaceName,
    ipv4,
    cidr,
    subnet,
    // Also serves as the notification ordering key. NTP/clock changes must
    // not make a genuinely newer interface look older to the backend.
    changedAt: previous?.signature === signature ? previous.changedAt : Math.max(now, (previous?.changedAt ?? -1) + 1),
  }
}


// `route print -4 0.0.0.0` on Windows: the default route with the lowest
// metric names the interface address that carries traffic (Wi-Fi vs. a
// Hyper-V/VPN adapter that merely has an IPv4 address).
function parseWindowsDefaultRouteAddress(text) {
  let best = null
  for (const line of String(text || '').split(/\r?\n/)) {
    const cols = line.trim().split(/\s+/)
    if (cols.length < 5 || cols[0] !== '0.0.0.0' || cols[1] !== '0.0.0.0') continue
    const address = cols[3]
    const metric = Number(cols[4])
    if (ipv4ToInt(address) === null || !Number.isFinite(metric)) continue
    if (!best || metric < best.metric) best = { address, metric }
  }
  return best ? best.address : null
}

function interfaceNameForAddress(interfaces, address) {
  if (!address) return null
  for (const [name, entries] of Object.entries(interfaces || {})) {
    if ((entries || []).some((entry) => entry.family === 'IPv4' && entry.address === address)) return name
  }
  return null
}

module.exports = {
  buildNetworkContext,
  interfaceNameForAddress,
  ipv4ToInt,
  networkAddress,
  parseWindowsDefaultRouteAddress,
  prefixFromNetmask,
}
