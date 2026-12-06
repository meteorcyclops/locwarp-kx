// Presentation-only prerequisites. The backend remains authoritative.
export function navigationStartBlock(mode: string, deviceCount: number, hasPosition: boolean, waypointCount: number, routeNeedsPosition = false) {
  if (deviceCount === 0) return 'ux.start_disconnected';
  if ((mode === 'loop' || mode === 'multistop') && waypointCount < 2) return 'ux.start_waypoints';
  if ((mode === 'loop' || mode === 'multistop') && routeNeedsPosition && !hasPosition) return 'ux.start_position';
  if ((mode === 'joystick' || mode === 'randomwalk') && !hasPosition) return 'ux.start_position';
  return null;
}
