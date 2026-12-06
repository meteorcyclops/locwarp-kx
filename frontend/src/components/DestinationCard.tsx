import React, { useRef, useState } from 'react';
import { useT } from '../i18n';

export interface Destination {
  lat: number;
  lng: number;
  name?: string;
}

interface Props {
  destination: Destination;
  deviceCount: number;
  hasPosition: boolean;
  routeMode: boolean;
  navigateMode: boolean;
  onTeleport: () => Promise<boolean | void> | boolean | void;
  onNavigate: () => Promise<boolean | void> | boolean | void;
  onAddWaypoint: () => void;
  onConnect: () => void;
  onClose: () => void;
  onComplete: () => void;
}

export default function DestinationCard(props: Props) {
  const t = useT();
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);
  const [error, setError] = useState('');
  const run = async (action: () => Promise<boolean | void> | boolean | void) => {
    if (inFlight.current || props.deviceCount === 0) return;
    inFlight.current = true;
    setBusy(true);
    setError('');
    try { if (await action() !== false) props.onComplete(); }
    catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { inFlight.current = false; setBusy(false); }
  };
  return (
    <section className="destination-card" aria-label={t('ux.preview')}>
      <div className="destination-card-heading">
        <span>{t('ux.preview')}</span>
        <button type="button" className="ux-text-button" onClick={props.onClose} disabled={busy} aria-label={t('generic.close')}>×</button>
      </div>
      <strong>{props.destination.name || t('ux.selected_point')}</strong>
      <span className="destination-coordinates">{props.destination.lat.toFixed(5)}, {props.destination.lng.toFixed(5)}</span>
      <p className="ux-help">{t('ux.preview_only')}</p>
      {props.deviceCount === 0 ? (
        <div className="destination-connect">
          <p className="ux-help">{t('ux.need_device')}</p>
          <button type="button" className="action-btn primary" onClick={props.onConnect}>{t('ux.connect')}</button>
        </div>
      ) : !props.routeMode ? (
        <>
          <p className="ux-help">{t('ux.targets', { n: props.deviceCount })}</p>
          <div className="destination-actions">
            <button type="button" className={'action-btn' + (!props.navigateMode ? ' primary' : '')}
              disabled={busy} onClick={() => void run(props.onTeleport)}>{busy ? t('ux.pending') : t('ux.go_teleport')}</button>
            <button type="button" className={'action-btn' + (props.navigateMode ? ' primary' : '')}
              disabled={busy || !props.hasPosition} title={!props.hasPosition ? t('ux.need_position') : undefined}
              onClick={() => void run(props.onNavigate)}>{t('ux.go_navigate')}</button>
          </div>
          {!props.hasPosition && <p className="ux-help">{t('ux.need_position')}</p>}
        </>
      ) : !props.hasPosition ? (
        <button type="button" className="action-btn" disabled={busy} onClick={() => void run(props.onTeleport)}>{t('ux.set_start')}</button>
      ) : null}
      {props.routeMode && <button type="button" className="action-btn" disabled={busy} onClick={() => { props.onAddWaypoint(); props.onComplete(); }}>{t('ux.add_waypoint')}</button>}
      {error && <p className="destination-error" role="alert">{error}</p>}
    </section>
  );
}
