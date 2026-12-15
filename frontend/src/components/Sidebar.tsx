'use client';

import { useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { fetchAlerts, fetchLineage, fetchRuns, fetchSecrets, openApp, testSpout, type RawAlertChannel, type RawLineageRipple } from '@/lib/api';
import { formatBytes, formatBytesInput, formatSlots, slotsWord } from '@/lib/resources';
import { useLiveStore, appState, atLeast, formatAge, mapRun, parseTs, runKey, stateColor, THEME_AMBER, THEME_DEMAND, THEME_SUCCESS, THEME_DANGER, THEME_BLOCKED, THEME_WAKE, THEME_BRAND } from '@/lib/store';
import { FreshnessAge, useNow } from '@/lib/clock';
import { computePipelines } from '@/lib/pipelines';
import type { Pond, PondInfo, PondRun } from '@/lib/types';
import { AlertChannelForm, ChannelRow } from './AlertsMenu';
import { DbtIcon } from './DbtIcon';
import { DuckSection } from './DuckSection';
import { OpenIcon, TableIcon } from './PondNode';
import { clock } from './RunHistory';
import { TraceChart } from './TraceChart';
import { ResourceChart, type CatchmentResourceMode, type PondResourceMode } from './ResourceChart';
import { RefreshEditor } from './RefreshEditor';
import { WindowEditor } from './WindowEditor';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";

function Btn({
  onClick,
  children,
  color = THEME_DEMAND,
  small = false,
  disabled = false,
  block = false,
}: {
  onClick: () => void;
  children: React.ReactNode;
  color?: string;
  small?: boolean;
  disabled?: boolean;
  block?: boolean;
}) {
  return (
    <button
      onClick={disabled ? undefined : onClick}
      disabled={disabled}
      style={{
        background: `${color}14`,
        border: `1px solid ${color}4d`,
        color,
        borderRadius: 6,
        padding: small ? '3px 9px' : '6px 11px',
        fontSize: small ? 11 : 12,
        cursor: disabled ? 'not-allowed' : 'pointer',
        fontWeight: 600,
        fontFamily: SANS,
        opacity: disabled ? 0.35 : 1,
        width: block ? '100%' : undefined,
        transition: 'background 120ms ease, border-color 120ms ease',
      }}
    >
      {children}
    </button>
  );
}

// A 4-column row of equal-width buttons — so the Trigger and Control rows line up.
const quadRow: React.CSSProperties = { display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: 6 };


function Label({ children }: { children: React.ReactNode }) {
  return (
    <div style={{ fontSize: 10.5, fontWeight: 600, color: '#71717a', letterSpacing: '0.06em', textTransform: 'uppercase', marginBottom: 7, fontFamily: SANS }}>
      {children}
    </div>
  );
}

function Section({ children }: { children: React.ReactNode }) {
  return <div style={{ borderTop: '1px solid rgba(255, 255, 255, 0.07)', paddingTop: 14, marginTop: 14 }}>{children}</div>;
}

// A bordered, tinted callout for a Pond's failed/blocked state — shown in the Refresh section in place of
// its controls (a Refresh has no effect while halted), so its presence is the signal.
function StatusCard({ color, title, children }: { color: string; title: string; children?: React.ReactNode }) {
  return (
    <div style={{ border: `1px solid ${color}`, background: `${color}14`, borderRadius: 6, padding: '10px 12px' }}>
      <div style={{ fontSize: 11, fontWeight: 700, color, letterSpacing: '0.06em', textTransform: 'uppercase', marginBottom: children ? 7 : 0 }}>
        {title}
      </div>
      {children && (
        <div style={{ fontSize: 12, color: '#d4d4d8', lineHeight: 1.6, wordBreak: 'break-word' }}>{children}</div>
      )}
    </div>
  );
}

// The reason a Pond is failed/killed/blocked (missing Sources / a failed upstream), with details.
// Null when the Pond is healthy.
function StatusBox({ info, ponds, canControl }: { info: PondInfo; ponds: Record<string, Pond>; canControl: boolean }) {
  const jumpToPond = useLiveStore((s) => s.jumpToPond);
  const bullets = (items: string[], render: (s: string) => React.ReactNode) => (
    <ul style={{ margin: 0, paddingLeft: 18, color: '#fafafa', listStyleType: 'disc', listStylePosition: 'outside' }}>
      {items.map((s) => <li key={s} style={{ marginTop: 2 }}>{render(s)}</li>)}
    </ul>
  );

  if (info.isFailed) {
    const contract = info.failureKind === 'contract';
    return (
      <StatusCard color={THEME_DANGER} title={contract ? 'Failed · Contract violation' : 'Failed'}>
        {contract && (
          <div style={{ color: '#a1a1aa', marginBottom: 6 }}>
            The publish was refused — last-good data is intact. Breaking schema changes need a major bump.
          </div>
        )}
        {info.error ?? 'The most recent Pond Run failed.'}
      </StatusCard>
    );
  }
  if (info.isKilled) {
    return (
      <StatusCard color={THEME_DANGER} title="Killed">
        Stopped by an operator.{canControl ? ' Wake, Force, or clear to resume.' : ''}
      </StatusCard>
    );
  }
  if (info.isBlocked) {
    if (info.blockedReason) {
      return <StatusCard color={THEME_BLOCKED} title="Blocked · Waiting for a Source asset">{info.blockedReason}</StatusCard>;
    }
    if (info.missingSources.length > 0) {
      return <StatusCard color={THEME_BLOCKED} title="Blocked · Missing Sources">{bullets(info.missingSources, (s) => s)}</StatusCard>;
    }
    if (info.blockedBy.length > 0) {
      return (
        <StatusCard color={THEME_BLOCKED} title="Blocked · Upstream unavailable">
          {bullets(info.blockedBy, (s) =>
            ponds[s] ? (
              <button
                type="button"
                onClick={() => jumpToPond(s)}
                style={{ background: 'none', border: 'none', padding: 0, color: '#fca5a5', textDecoration: 'underline', cursor: 'pointer', font: 'inherit' }}
              >
                {ponds[s].name}
              </button>
            ) : (
              s
            ),
          )}
        </StatusCard>
      );
    }
    return <StatusCard color={THEME_BLOCKED} title="Blocked" />;
  }
  if (info.memory?.position) {
    const { position, need, of } = info.memory;
    return (
      <StatusCard color={THEME_AMBER} title="Waiting for memory">
        {position === 1 ? 'Next' : `Number ${position}`} in the queue for this machine’s memory. It needs {need} of {of} slots.
      </StatusCard>
    );
  }
  return null;
}

// An App node: where it's served, its instance, the Sources whose freshness it reads, and its own Control set
// (Restart and Kill: Force, Wake and Sleep mean little for a node whose Runs are passes).
function AppPanel({ pond, canDemand, canControl, onOptions, mobile }: {
  pond: Pond; canDemand: boolean; canControl: boolean; onOptions: () => void; mobile: boolean;
}) {
  const info = useLiveStore((s) => s.pondInfo[pond.id]);
  const view = useLiveStore((s) => s.pondViews[pond.id]);
  const ponds = useLiveStore((s) => s.ponds);
  const pondViews = useLiveStore((s) => s.pondViews);
  const now = useNow(true);
  const jumpToPond = useLiveStore((s) => s.jumpToPond);
  const openDataViewer = useLiveStore((s) => s.openDataViewer);
  const restartApp = useLiveStore((s) => s.restartApp);
  const kill = useLiveStore((s) => s.kill);
  const runs = useLiveStore((s) => s.selectedPondRuns);
  if (!info) return null;
  const state = appState(info);
  const app = info.app;
  const inst = app?.instance ?? null;
  const halted = info.isFailed || info.isKilled || info.isBlocked;

  let instance: React.ReactNode;
  if (info.isFailed) {
    instance = <StatusCard color={THEME_DANGER} title="Failed">{info.error ?? 'The App stopped.'}</StatusCard>;
  } else if (info.isKilled) {
    instance = (
      <StatusCard color={THEME_DANGER} title="Killed">
        Stopped by an operator.{canControl ? ' Restart to bring it back.' : ''}
      </StatusCard>
    );
  } else if (halted) {
    instance = <StatusBox info={info} ponds={ponds} canControl={canControl} />;
  } else if (inst) {
    const idleAt = inst.idleAt ? parseTs(inst.idleAt) : null;
    instance = (
      <div style={{ fontSize: 12, color: '#a1a1aa', lineHeight: 1.7 }}>
        <div>
          <span style={{ color: THEME_BRAND, fontWeight: 700 }}>{state === 'running' ? 'Running' : 'Starting'}</span>
          {inst.count > 1 && <span style={{ color: '#a1a1aa' }}> {inst.count} instances</span>}
          {inst.elsewhere > 0 && (
            <span style={{ color: '#71717a' }}>
              {inst.count > 1 ? ` (${inst.elsewhere === inst.count ? 'all' : inst.elsewhere} elsewhere)` : ' elsewhere'}
            </span>
          )}
          <span style={{ color: '#52525b' }}> · </span>since {clock(inst.readyAt ?? inst.startedAt)}
        </div>
        {state === 'running' && (
          <div>
            {inst.active > 0
              ? `${inst.active} request${inst.active === 1 ? '' : 's'} in flight`
              : idleAt !== null
                ? `Stops when idle in ${formatAge(now, Math.max(idleAt, now))}`  // the time from now to idleAt
                : app?.idleTimeoutS === 0 ? 'Keeps running until stopped' : 'Idle'}
          </div>
        )}
        {inst.pressed && (
          <div style={{ color: THEME_AMBER }} title={inst.pressed}>At its maximum instances under load</div>
        )}
      </div>
    );
  } else {
    instance = <div style={{ fontSize: 12, color: '#71717a', lineHeight: 1.7 }}>Stopped. The next request starts it.</div>;
  }

  return (
    <>
      <Section>
        <div style={{ fontSize: 18, fontWeight: 700, color: '#f4f4f5', lineHeight: 1.2, wordBreak: 'break-word', marginBottom: 8 }}>
          {pond.name}
        </div>
        <div style={{ fontSize: 11, color: '#71717a', marginBottom: 10, lineHeight: 1.7 }}>
          <div>
            app<span style={{ color: '#52525b' }}> · </span>v<span style={{ color: '#a1a1aa' }}>{info.version}</span>
            {app?.deployedAt && (
              <>
                <span style={{ color: '#52525b' }}> · </span>
                deployed <span style={{ color: '#a1a1aa' }}>{formatAge(parseTs(app.deployedAt), now)}</span> ago
              </>
            )}
          </div>
          <div>
            data fresh <span style={{ color: '#a1a1aa' }}>{formatAge(view?.endF ?? 0, now)}</span> old
          </div>
        </div>
        {app && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            <button
              onClick={() => openApp(app.path)}
              style={{
                width: '100%', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8,
                background: `${THEME_BRAND}14`, border: `1px solid ${THEME_BRAND}66`, borderRadius: 6, padding: '8px 12px',
                color: THEME_BRAND, fontSize: 12, fontWeight: 600, cursor: 'pointer', fontFamily: SANS,
              }}
            >
              <OpenIcon /> Open App
            </button>
            {(app.records || app.media) && app.dataState && (
              <button
                onClick={() => openDataViewer(pond.id)}
                style={{
                  width: '100%', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8,
                  background: '#18181d', border: '1px solid rgba(255, 255, 255, 0.12)', borderRadius: 6, padding: '7px 12px',
                  color: '#e4e4e7', fontSize: 12, fontWeight: 600, cursor: 'pointer', fontFamily: SANS,
                }}
              >
                <TableIcon /> View Records &amp; Media
              </button>
            )}
          </div>
        )}
        {pond.sources.length > 0 && (
          <div style={{ marginTop: 14 }}>
            <Label>Sources</Label>
            {pond.sources.map((sid) => (
              <button
                key={sid}
                type="button"
                className="ds-link-row"
                onClick={() => jumpToPond(sid)}
                style={{
                  width: '100%', display: 'flex', alignItems: 'center', fontSize: 12, color: '#a1a1aa',
                  marginBottom: 2, gap: 8, background: 'transparent', border: 'none', borderRadius: 5,
                  padding: '3px 6px', margin: '0 -6px 2px', cursor: 'pointer', fontFamily: SANS, textAlign: 'left',
                }}
              >
                <span style={{ flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis' }}>{ponds[sid]?.name ?? sid}</span>
                <span style={{ color: '#71717a', fontFamily: MONO, fontSize: 11 }}>{formatAge(pondViews[sid]?.endF ?? 0, now)}</span>
              </button>
            ))}
          </div>
        )}
      </Section>

      <Section>
        <Label>Instance</Label>
        {instance}
      </Section>

      {/* A Refresh has no effect while halted; the reason is shown above. */}
      {!halted && (
        <Section>
          <Label>Refresh</Label>
          <RefreshEditor pond={pond} canDemand={canDemand} />
        </Section>
      )}

      {canControl && (
        <Section>
          <Label>Control</Label>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, 1fr)', gap: 6 }}>
            <Btn block onClick={() => restartApp(pond.id)} color={THEME_SUCCESS}>Restart</Btn>
            <Btn block onClick={() => kill(pond.id)} color={THEME_DANGER} disabled={info.isKilled}>Kill</Btn>
          </div>
        </Section>
      )}

      <div style={{ borderTop: '1px solid #27272a', marginTop: 14, paddingTop: 14 }}>
        <button
          onClick={onOptions}
          style={{
            width: '100%', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8,
            background: '#1a1a1f', border: '1px solid #3f3f46', borderRadius: 6, padding: '8px 12px',
            color: '#a1a1aa', fontSize: 12, fontWeight: 600, cursor: 'pointer', fontFamily: 'inherit',
          }}
        >
          ⚙ Options
        </button>
      </div>

      {/* Desktop shows the data timing in the bottom-right quadrant (TracePanel); mobile keeps it here. */}
      {mobile && (
        <Section>
          <RunTrace points={pondTrace(runs.slice(0, RUN_CAP))} app />
        </Section>
      )}
    </>
  );
}

// A Spout node (egress) — its destination + state, and the Control set on its standing Wake.
function SpoutPanel({ pond, canControl }: { pond: Pond; canControl: boolean }) {
  const info = useLiveStore((s) => s.pondInfo[pond.id]);
  const view = useLiveStore((s) => s.pondViews[pond.id]);
  const now = useNow(true);
  const spoutControl = useLiveStore((s) => s.spoutControl);
  const removeSpout = useLiveStore((s) => s.removeSpout);
  const cfg = info?.spout;
  if (!cfg) return null;
  const state = info?.isKilled ? 'killed' : info?.isFailed ? 'failed' : cfg.armed ? 'armed' : 'asleep';
  return (
    <>
      <Section>
        <Label>Spout · egress</Label>
        <div style={{ fontSize: 11, color: '#a1a1aa', wordBreak: 'break-all', marginBottom: 6 }}>→ {cfg.destination}</div>
        <div style={{ fontSize: 11, color: '#71717a', lineHeight: 1.7 }}>
          <div>table <span style={{ color: '#a1a1aa' }}>{cfg.table ?? 'all'}</span> · mode <span style={{ color: '#a1a1aa' }}>{cfg.mode}</span></div>
          <div>delivered <span style={{ color: '#a1a1aa' }}>{formatAge(view?.endF ?? 0, now)}</span> old · {state}</div>
        </div>
        {info?.isFailed && info.error && (
          <div style={{ marginTop: 8, border: `1px solid ${THEME_DANGER}`, background: `${THEME_DANGER}14`, borderRadius: 6, padding: '8px 10px', fontSize: 12, color: '#d4d4d8', wordBreak: 'break-word' }}>
            {info.error}
          </div>
        )}
      </Section>
      {canControl && (
        <Section>
          <Label>Control</Label>
          <div style={quadRow}>
            <Btn block onClick={() => spoutControl(pond.id, 'force')} color={THEME_SUCCESS}>Force</Btn>
            <Btn block onClick={() => spoutControl(pond.id, cfg.armed ? 'sleep' : 'wake')} color={cfg.armed ? THEME_BLOCKED : THEME_WAKE}>
              {cfg.armed ? 'Sleep' : 'Wake'}
            </Btn>
            <Btn block onClick={() => spoutControl(pond.id, 'kill')} color={THEME_DANGER}>Kill</Btn>
            <Btn block onClick={() => spoutControl(pond.id, 'clear')} color={THEME_AMBER}>Clear</Btn>
          </div>
          <div style={{ marginTop: 6 }}>
            <Btn onClick={() => removeSpout(pond.id)} color={THEME_DANGER}>Remove Spout</Btn>
          </div>
        </Section>
      )}
      <Section>
        <Label>Windows</Label>
        <WindowEditor pond={pond} readOnly={!canControl} />
      </Section>
    </>
  );
}

// The egress Spouts on a source Pond — list (click to inspect) + an add form whose credentials are
// *names* (assembled as ${env:NAME} or ${secret:NAME}), never values; a value never crosses the wire.
function SpoutEditor({ sourceId, canControl }: { sourceId: string; canControl: boolean }) {
  const ponds = useLiveStore((s) => s.ponds);
  const pondInfo = useLiveStore((s) => s.pondInfo);
  const addSpout = useLiveStore((s) => s.addSpout);
  const selectPond = useLiveStore((s) => s.selectPond);
  const spouts = Object.values(ponds).filter((p) => p.isSpout && p.sources.includes(sourceId));

  const [open, setOpen] = useState(false);
  const [scheme, setScheme] = useState('s3');
  const [path, setPath] = useState('');
  // A DuckLake's data path (where a new lake keeps its files; an existing lake remembers its own).
  const [dataPath, setDataPath] = useState('');
  // A Databricks Spout's SQL warehouse id and the Volume it stages through.
  const [warehouse, setWarehouse] = useState('');
  const [volume, setVolume] = useState('');
  const [table, setTable] = useState('');
  const [keyVar, setKeyVar] = useState('');
  const [secretVar, setSecretVar] = useState('');
  // Where the credential names resolve from: the Catchment's process env (${env:NAME}), or the
  // catchment-wide write-only secret store (${secret:NAME}, set under the brand box).
  const [credKind, setCredKind] = useState<'env' | 'secret'>('env');
  const [storedNames, setStoredNames] = useState<string[]>([]);
  const [mode, setMode] = useState('auto');
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  // The connection-test outcome (the "Test" button), tagged with the destination it ran against so it
  // only shows while that destination is still in the form (no effect needed to clear it on edits).
  const [testResult, setTestResult] = useState<{ destination: string; ok: boolean; error?: string } | null>(null);
  const [testing, setTesting] = useState(false);

  // Offer the stored secret names as a datalist once the form opens (full access only — the names
  // route is full-gated; a 403 just leaves the list empty).
  useEffect(() => {
    if (open && canControl) fetchSecrets().then((s) => setStoredNames(s.map((n) => n.name))).catch(() => setStoredNames([]));
  }, [open, canControl]);

  if (!canControl && spouts.length === 0) return null;
  const fld: React.CSSProperties = { ...numInput, width: '100%', boxSizing: 'border-box' };

  const buildDestination = () => {
    const ref = (name: string) => `\${${credKind}:${name.trim()}}`;
    if (scheme === 'file') return `file://${path}`;
    if (scheme === 'postgres') return `postgres://${path}`;
    const q: string[] = [];
    if (scheme === 'ducklake' && dataPath.trim()) q.push(`data_path=${dataPath.trim()}`);
    if (scheme === 'databricks') {
      if (warehouse.trim()) q.push(`warehouse=${warehouse.trim()}`);
      if (volume.trim()) q.push(`volume=${volume.trim()}`);
    }
    const [keyParam, secretParam] = scheme === 'databricks' ? ['client_id', 'client_secret'] : ['key_id', 'secret'];
    if (keyVar.trim()) q.push(`${keyParam}=${ref(keyVar)}`);
    if (secretVar.trim()) q.push(`${secretParam}=${ref(secretVar)}`);
    if (scheme === 'ducklake') return `ducklake:${path}${q.length ? '?' + q.join('&') : ''}`;
    return `${scheme}://${path}${q.length ? '?' + q.join('&') : ''}`;
  };

  const test = async () => {
    setErr(null);
    setTestResult(null);
    setTesting(true);
    const destination = buildDestination();
    try {
      setTestResult({ destination, ...(await testSpout(sourceId, destination)) });
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'test failed');
    } finally {
      setTesting(false);
    }
  };

  const submit = async () => {
    setErr(null);
    setBusy(true);
    try {
      await addSpout(sourceId, { destination: buildDestination(), table: table.trim() || null, mode });
      setOpen(false);
      setPath('');
      setDataPath('');
      setWarehouse('');
      setVolume('');
      setTable('');
      setKeyVar('');
      setSecretVar('');
      setTestResult(null);
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'failed to add');
    } finally {
      setBusy(false);
    }
  };

  return (
    <Section>
      <Label>Spouts · egress</Label>
      {spouts.length === 0 && !open && <div style={{ fontSize: 12, color: '#52525b', marginBottom: 6 }}>None.</div>}
      {spouts.map((sp) => (
        <div
          key={sp.id}
          role="button"
          onClick={() => selectPond(sp.id)}
          style={{ fontSize: 12, marginBottom: 4, cursor: 'pointer', display: 'flex', justifyContent: 'space-between', gap: 8 }}
        >
          <span style={{ color: pondInfo[sp.id]?.isFailed ? THEME_DANGER : '#a1a1aa', flexShrink: 0 }}>
            {sp.name.split('#').slice(1).join('#')}
          </span>
          <span style={{ color: '#52525b', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {pondInfo[sp.id]?.spout?.destination ?? ''} ›
          </span>
        </div>
      ))}
      {canControl && (open ? (
        <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 6 }}>
          <div style={{ display: 'flex', gap: 6 }}>
            <select value={scheme} onChange={(e) => setScheme(e.target.value)} style={selectInput}>
              <option value="s3">s3://</option>
              <option value="gs">gs://</option>
              <option value="abfss">abfss://</option>
              <option value="file">file://</option>
              <option value="postgres">postgres://</option>
              <option value="ducklake">ducklake:</option>
              <option value="databricks">databricks://</option>
            </select>
            <input
              value={path}
              onChange={(e) => setPath(e.target.value)}
              placeholder={
                scheme === 'file' ? '/abs/path'
                  : scheme === 'postgres' ? 'user:${env:PW}@host/db'
                  : scheme === 'ducklake' ? 'sqlite:/srv/lake/meta.sqlite'
                  : scheme === 'databricks' ? 'host/catalog.schema (or /catalog.schema)'
                  : scheme === 'abfss' ? 'container@account.dfs.core.windows.net/prefix'
                  : 'bucket/prefix'
              }
              style={{ ...fld, flex: 1 }}
            />
          </div>
          {scheme === 'ducklake' && (
            <input
              value={dataPath}
              onChange={(e) => setDataPath(e.target.value)}
              placeholder="data path, for a new lake (e.g. s3://bucket/lake/)"
              style={fld}
            />
          )}
          {scheme === 'databricks' && (
            <>
              <input value={warehouse} onChange={(e) => setWarehouse(e.target.value)} placeholder="SQL warehouse id" style={fld} />
              <input
                value={volume}
                onChange={(e) => setVolume(e.target.value)}
                placeholder="Volume to stage through (/Volumes/catalog/schema/name)"
                style={fld}
              />
            </>
          )}
          {(scheme === 's3' || scheme === 'gs' || scheme === 'databricks'
            || (scheme === 'ducklake' && /^(s3|gs):\/\//.test(dataPath.trim()))) && (
            <>
              <select value={credKind} onChange={(e) => setCredKind(e.target.value as 'env' | 'secret')} style={selectInput}>
                <option value="env">env var</option>
                <option value="secret">stored secret</option>
              </select>
              <input
                value={keyVar}
                onChange={(e) => setKeyVar(e.target.value)}
                list={credKind === 'secret' ? 'spout-secret-names' : undefined}
                placeholder={scheme === 'databricks'
                  ? `client id — ${credKind === 'secret' ? 'secret name' : 'env var name'} (blank = the Catchment's own)`
                  : `key id — ${credKind === 'secret' ? 'secret name' : 'env var name'} (e.g. AWS_KEY)`}
                style={fld}
              />
              <input
                value={secretVar}
                onChange={(e) => setSecretVar(e.target.value)}
                list={credKind === 'secret' ? 'spout-secret-names' : undefined}
                placeholder={scheme === 'databricks'
                  ? `client secret — ${credKind === 'secret' ? 'secret name' : 'env var name'}`
                  : `secret — ${credKind === 'secret' ? 'secret name' : 'env var name'} (e.g. AWS_SECRET)`}
                style={fld}
              />
              {credKind === 'secret' && (
                <datalist id="spout-secret-names">
                  {storedNames.map((n) => <option key={n} value={n} />)}
                </datalist>
              )}
            </>
          )}
          <div style={{ display: 'flex', gap: 6 }}>
            <input value={table} onChange={(e) => setTable(e.target.value)} placeholder="table (blank = all)" style={{ ...fld, flex: 1 }} />
            <select value={mode} onChange={(e) => setMode(e.target.value)} style={selectInput}>
              <option value="auto">auto</option>
              <option value="full">full</option>
              <option value="append">append</option>
              <option value="changes">changes</option>
            </select>
          </div>
          <div style={{ fontSize: 10, color: '#52525b', lineHeight: 1.5 }}>
            Credentials are <b>names</b>, not values — {credKind === 'secret'
              ? 'resolved from the Catchment’s secret store'
              : 'read from the Catchment’s environment'} at delivery time.
          </div>
          {err && <div style={{ fontSize: 11, color: THEME_DANGER, wordBreak: 'break-word' }}>{err}</div>}
          {testResult && testResult.destination === buildDestination() && (
            <div style={{ fontSize: 11, color: testResult.ok ? THEME_SUCCESS : THEME_DANGER, wordBreak: 'break-word' }}>
              {testResult.ok ? '✓ connection ok' : `✕ ${testResult.error ?? 'connection failed'}`}
            </div>
          )}
          <div style={{ display: 'flex', gap: 6 }}>
            <Btn small onClick={test} color={THEME_AMBER} disabled={testing || busy || !path.trim()}>
              {testing ? 'Testing…' : 'Test'}
            </Btn>
            <Btn small onClick={submit} color={THEME_SUCCESS} disabled={busy || testing || !path.trim()}>Add</Btn>
            <Btn small onClick={() => { setOpen(false); setErr(null); setTestResult(null); }} color={THEME_BLOCKED}>Cancel</Btn>
          </div>
        </div>
      ) : (
        <div style={{ marginTop: 6 }}>
          <Btn block onClick={() => setOpen(true)} color={THEME_BRAND}>+ Add Spout</Btn>
        </div>
      ))}
    </Section>
  );
}

// The notification channels scoped to this Pond (full access only) — list (with per-channel Test +
// remove) + an add form pinned to this Pond's name. Catchment-wide channels are managed under the
// "Alerts" button by Collapse-all; this section is the per-Pond view of the same alert_channel store.
// The observed table-level lineage of the selected Pond (plans/lineage.md Phase 1): what each Ripple
// actually read (per source) and wrote on its latest recorded run — recorded at the call, never inferred.
function LineageSection({ pond }: { pond: Pond }) {
  const major = useLiveStore((s) => s.pondInfo[pond.id]?.major);
  const [ripples, setRipples] = useState<RawLineageRipple[] | null>(null);

  // Load once on mount — keyed by pond id in the parent, so a pond switch remounts fresh.
  useEffect(() => {
    fetchLineage(pond.name, major)
      .then((ps) => setRipples(ps.find((p) => p.id === pond.id)?.ripples ?? []))
      .catch(() => setRipples([]));
  }, [pond.id, pond.name, major]);

  if (!ripples || ripples.length === 0) return null; // nothing recorded yet — say nothing, not "unknown"
  return (
    <Section>
      <Label>Lineage · observed</Label>
      {ripples.map((r) => (
        <div key={r.ripple} style={{ fontSize: 11, marginBottom: 6, lineHeight: 1.6 }}>
          <div style={{ color: '#e4e4e7' }}>{r.ripple}</div>
          {r.reads.map((rd) => (
            <div key={`${rd.source ?? ''}.${rd.table}`} style={{ color: '#71717a', paddingLeft: 10 }}>
              ← {rd.source ? `${rd.source}.${rd.table}` : <span>{rd.table} <span style={{ color: '#52525b' }}>(own)</span></span>}
            </div>
          ))}
          {r.writes.map((w) => (
            <div key={w} style={{ color: THEME_SUCCESS, paddingLeft: 10 }}>→ {w}</div>
          ))}
        </div>
      ))}
    </Section>
  );
}

function AlertEditor({ pond, canControl }: { pond: Pond; canControl: boolean }) {
  const [channels, setChannels] = useState<RawAlertChannel[]>([]);
  const [open, setOpen] = useState(false);

  const load = () =>
    fetchAlerts().then((cs) => setChannels(cs.filter((c) => c.scope === pond.id))).catch(() => setChannels([]));
  // Load once on mount — the parent keys this component by pond id, so a pond switch remounts it fresh.
  useEffect(() => { if (canControl) void load(); }, [canControl]); // eslint-disable-line react-hooks/exhaustive-deps

  if (!canControl) return null;
  return (
    <Section>
      <Label>Alerts</Label>
      {channels.length === 0 && !open && <div style={{ fontSize: 12, color: '#52525b', marginBottom: 6 }}>None.</div>}
      {channels.map((c) => <ChannelRow key={c.name} channel={c} onChanged={load} />)}
      {open ? (
        <div style={{ marginTop: 8 }}>
          <AlertChannelForm fixedScope={pond.id} onAdded={() => { setOpen(false); void load(); }} />
          <div style={{ marginTop: 6 }}>
            <Btn small onClick={() => setOpen(false)} color={THEME_BLOCKED}>Cancel</Btn>
          </div>
        </div>
      ) : (
        <div style={{ marginTop: 6 }}>
          <Btn block onClick={() => setOpen(true)} color={THEME_BRAND}>+ Add Alert</Btn>
        </div>
      )}
    </Section>
  );
}

const numInput: React.CSSProperties = {
  width: 64,
  background: '#1a1a1f',
  border: '1px solid #3f3f46',
  borderRadius: 4,
  color: '#e4e4e7',
  padding: '3px 6px',
  fontSize: 12,
};

const selectInput: React.CSSProperties = { ...numInput, width: 'auto' };

const ms = (iso: string | null): number => parseTs(iso);

// The plot shows at most this many (most-recent) runs; older windows are reached via the date range.
const RUN_CAP = 50;

// A per-run point on the timing trace, one per run that has a duration (both timestamps). `age` is how old
// the run's data was when it completed (completion time minus its freshness). `run` is the Pond Run it maps
// to, so a click selects it (opening Run Detail) and a selected run highlights back here.
type TracePoint = { key: string; time: number; duration: number; age: number; run: PondRun };

// Per-run points for a set of Pond Runs — each run's completion time + its duration. Sorted ascending by
// time so the plot renders oldest→newest regardless of the source order (the feed is newest-first, but a
// "from"-anchored range fetch comes back ascending).
function pondTrace(runs: PondRun[]): TracePoint[] {
  const pts: TracePoint[] = [];
  for (const r of runs) {
    if (r.startedAt && r.finishedAt) {
      const time = ms(r.finishedAt);
      pts.push({ key: runKey(r), time, duration: time - ms(r.startedAt), age: time - ms(r.f), run: r });
    }
  }
  return pts.sort((a, b) => a.time - b.time);
}

// Per-run points for one Ripple across the Pond's run history — plots the *ripple's* timing, but still
// maps to the containing Pond Run (Run Detail is per Pond Run). Sorted ascending by time.
function rippleTrace(runs: PondRun[], rippleName: string): TracePoint[] {
  const pts: TracePoint[] = [];
  for (const r of runs) {
    const rr = r.ripples?.find((x) => x.ripple === rippleName);
    if (rr?.startedAt && rr?.finishedAt) {
      const time = ms(rr.finishedAt);
      pts.push({ key: runKey(r), time, duration: time - ms(rr.startedAt), age: time - ms(r.f), run: r });
    }
  }
  return pts.sort((a, b) => a.time - b.time);
}

// The interactive timing chart wired to run selection: clicking a point opens that run in Run Detail;
// the selected run (from anywhere, e.g. a Run History click) enlarges its point here. An App's runs are
// instant passes with no Run Detail to open: its chart is interval and age, and not clickable.
function RunTrace({ points, app = false, width, height }: { points: TracePoint[]; app?: boolean; width?: number; height?: number }) {
  const selectRun = useLiveStore((s) => s.selectRun);
  const selectedRun = useLiveStore((s) => s.selectedRun);
  const selectedKey = selectedRun && !app ? runKey(selectedRun) : null;
  return (
    <TraceChart
      points={points}
      selectedKey={selectedKey}
      durations={!app}
      empty={app ? 'No data yet.' : undefined}
      width={width}
      height={height}
      onSelect={app ? undefined : (key) => { const p = points.find((x) => x.key === key); if (p) selectRun(p.run); }}
    />
  );
}

// ─── Options modal: the rarely-needed per-Pond config, off the always-visible sidebar ───────────────

const modalBackdrop: React.CSSProperties = {
  position: 'fixed', inset: 0, zIndex: 1100, display: 'flex', alignItems: 'center', justifyContent: 'center',
  background: 'rgba(7,9,12,0.8)', backdropFilter: 'blur(4px)', fontFamily: SANS,
};

function PondOptionsModal({ pond, canControl, onClose }: { pond: Pond; canControl: boolean; onClose: () => void }) {
  const pondInfo = useLiveStore((s) => s.pondInfo);
  const setBudget = useLiveStore((s) => s.setBudget);
  const setDuck = useLiveStore((s) => s.setDuck);
  const cloudEnabled = useLiveStore((s) => s.cloud?.cloud_enabled ?? false);
  const info = pondInfo[pond.id];
  // Retry-budget inputs, seeded from the Pond's live config (the modal remounts per pond, so a plain
  // initializer is enough — no re-seed-on-poll dance needed).
  const [immRetries, setImmRetries] = useState(info ? String(info.immediateRetries) : '0');
  const [srcRetries, setSrcRetries] = useState(info ? String(info.sourceRetries) : '0');
  const [memInput, setMemInput] = useState(() =>
    formatBytesInput(info?.memory?.overrideBytes ?? info?.memory?.declaredBytes ?? null),
  );
  const [memErr, setMemErr] = useState<string | null>(null);
  const [memBusy, setMemBusy] = useState(false);

  // The cloud gate is event-driven — freshen it when this modal opens (its Compute section reads it).
  useEffect(() => { void useLiveStore.getState().refreshCloud(); }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose();
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  const saveMemory = async () => {
    setMemErr(null);
    setMemBusy(true);
    try {
      const trimmed = memInput.trim();
      if (!trimmed) {
        await setDuck(pond.id, { clear_memory: true });
      } else {
        await setDuck(pond.id, { memory_bytes: trimmed });
      }
    } catch (e) {
      setMemErr(e instanceof Error ? e.message : 'Invalid memory size');
    } finally {
      setMemBusy(false);
    }
  };

  const resetMemory = async () => {
    setMemErr(null);
    setMemBusy(true);
    try {
      await setDuck(pond.id, { clear_memory: true });
      setMemInput(formatBytesInput(info?.memory?.declaredBytes ?? null));
    } catch (e) {
      setMemErr(e instanceof Error ? e.message : 'Reset failed');
    } finally {
      setMemBusy(false);
    }
  };

  const mem = info?.memory ?? null;

  return (
    <div onClick={onClose} style={modalBackdrop}>
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          background: '#15151a', border: '1px solid #27272a', borderRadius: 10, width: 'min(460px, 92vw)',
          maxHeight: '82vh', display: 'flex', flexDirection: 'column', overflow: 'hidden', color: '#e4e4e7',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '12px 16px', borderBottom: '1px solid #27272a', flexShrink: 0 }}>
          <span style={{ fontSize: 13, fontWeight: 700, color: '#e4e4e7' }}>{pond.name}</span>
          <span style={{ fontSize: 11, color: '#71717a' }}>Options</span>
          <button
            onClick={onClose}
            title="Close (Esc)"
            style={{ marginLeft: 'auto', background: 'transparent', border: '1px solid #3f3f46', borderRadius: 5,
                     color: '#a1a1aa', fontSize: 13, lineHeight: 1, padding: '4px 9px', cursor: 'pointer', fontFamily: 'inherit' }}
          >
            ✕
          </button>
        </div>
        <div style={{ overflowY: 'auto', padding: '0 16px 16px', minHeight: 0 }}>
          {/* Retry budgets (full only). */}
          {canControl && (
            <Section>
              <Label>Failures · retry budgets</Label>
              {/* An App's on-change budget is always 0: its failure is its process's, never retried by a Source. */}
              {([
                ['Immediate Retries', immRetries, setImmRetries],
                ['On Change Retries', srcRetries, setSrcRetries],
              ] as const).filter(([label]) => !pond.isApp || label === 'Immediate Retries').map(([label, value, setValue]) => (
                <div key={label} style={{ display: 'flex', gap: 6, alignItems: 'center', marginBottom: 6 }}>
                  <span style={{ flex: 1, fontSize: 11, color: '#a1a1aa' }}>{label}</span>
                  <input type="number" min="0" step="1" value={value} onChange={(e) => setValue(e.target.value)} style={{ ...numInput, width: 48 }} />
                  <Btn
                    small
                    color={THEME_WAKE}
                    onClick={() => setBudget(pond.id, Math.max(0, parseInt(immRetries) || 0), Math.max(0, parseInt(srcRetries) || 0))}
                  >
                    Set
                  </Btn>
                </div>
              ))}
            </Section>
          )}
          {/* Memory allocation override (always available for regular Ponds & Apps, not gated on cloud). */}
          {canControl && !pond.isDraw && !pond.isSpout && (
            <Section>
              <Label>Memory</Label>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', fontSize: 11, color: '#94a3b8', marginBottom: 6, fontFamily: MONO }}>
                <span>
                  declared {mem?.declaredBytes ? formatBytes(mem.declaredBytes) : 'default'}
                  {mem?.overrideBytes != null && (
                    <span style={{ color: THEME_BRAND, marginLeft: 6 }}>· override {formatBytes(mem.overrideBytes)}</span>
                  )}
                </span>
                {mem && mem.of > 0 && !pond.isApp && (
                  <span style={{ color: '#64748b' }}>
                    {formatSlots(mem.need)}/{mem.of} {slotsWord(mem.need)}
                  </span>
                )}
              </div>
              <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                <input
                  type="text"
                  value={memInput}
                  disabled={memBusy}
                  placeholder={mem?.slotBytes ? `${formatBytesInput(mem.slotBytes)} (1 slot)` : 'e.g. 4GB'}
                  onChange={(e) => setMemInput(e.target.value)}
                  onKeyDown={(e) => { if (e.key === 'Enter') void saveMemory(); }}
                  style={{ ...numInput, flex: 1, width: 'auto', fontFamily: MONO }}
                />
                <Btn small color={THEME_BRAND} disabled={memBusy} onClick={() => void saveMemory()}>
                  Set
                </Btn>
                {mem?.overrideBytes != null && (
                  <Btn small color="#94a3b8" disabled={memBusy} onClick={() => void resetMemory()}>
                    Reset
                  </Btn>
                )}
              </div>
              {memErr && <div style={{ fontSize: 11, color: THEME_DANGER, marginTop: 4 }}>{memErr}</div>}
            </Section>
          )}
          {/* Compute config (full only; Draws/Spouts carry none). Hidden unless cloud is enabled — with
              no remote backend every Duck runs on the Catchment box, so there is nothing to configure. */}
          {canControl && cloudEnabled && info?.duck && (
            <Section>
              <Label>Compute</Label>
              <DuckSection pondId={pond.id} duck={info.duck} flockError={info.flockError} />
            </Section>
          )}
          {/* Egress Spouts — a Draw can't be a source. */}
          {!pond.isDraw && !pond.isApp && <SpoutEditor sourceId={pond.id} canControl={canControl} />}
          {/* Observed lineage (read-visible) + alert channels scoped to this Pond. An App records none. */}
          {!pond.isDraw && !pond.isApp && <LineageSection key={`lin-${pond.id}`} pond={pond} />}
          <AlertEditor key={pond.id} pond={pond} canControl={canControl} />
        </div>
      </div>
    </div>
  );
}

// ─── Run-timing panel: the bottom-right quadrant (Pond sidebar column × the run-history bottom bar) ──

const dateInput: React.CSSProperties = {
  flex: 1, minWidth: 0, background: '#18181b', border: '1px solid #3f3f46', borderRadius: 5, color: '#a1a1aa',
  padding: '2px 4px', fontSize: 10, fontFamily: 'inherit', outline: 'none', colorScheme: 'dark',
};

// A per-bound clear (✕) — fixed-width so both bound rows' inputs stay equal; greyed/disabled when empty.
function ClearX({ active, onClick, title }: { active: boolean; onClick: () => void; title: string }) {
  return (
    <button
      onClick={onClick}
      disabled={!active}
      title={title}
      style={{ width: 14, flexShrink: 0, textAlign: 'center', background: 'transparent', border: 'none',
               color: active ? '#a1a1aa' : '#3f3f46', cursor: active ? 'pointer' : 'default', fontSize: 12,
               padding: 0, fontFamily: 'inherit' }}
    >
      ✕
    </button>
  );
}

const panelTabBtn = (active: boolean): React.CSSProperties => ({
  background: active ? 'rgba(6, 196, 230, 0.14)' : 'transparent',
  border: `1px solid ${active ? 'rgba(6, 196, 230, 0.45)' : 'rgba(203, 213, 225, 0.12)'}`,
  borderRadius: 5,
  padding: '2px 7px',
  fontSize: 10,
  fontWeight: 600,
  letterSpacing: '0.05em',
  textTransform: 'uppercase',
  color: active ? THEME_BRAND : '#94a3b8',
  cursor: 'pointer',
  fontFamily: SANS,
});

function ExpandIcon() {
  return (
    <svg width={12} height={12} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth={1.6} strokeLinecap="round" strokeLinejoin="round">
      <path d="M10 2h4v4M6 14H2v-4M14 2l-5 5M2 14l5-5" />
    </svg>
  );
}

function ChartModal({
  title,
  mode,
  setMode,
  canShowTiming,
  pondId,
  points,
  isApp,
  runs,
  pondResMode,
  setPondResMode,
  catchmentResMode,
  setCatchmentResMode,
  onClose,
}: {
  title: string;
  mode: 'timing' | 'resources';
  setMode: (m: 'timing' | 'resources') => void;
  canShowTiming: boolean;
  pondId: string | null;
  points: TracePoint[] | null;
  isApp: boolean;
  runs: PondRun[];
  pondResMode: PondResourceMode;
  setPondResMode: (m: PondResourceMode) => void;
  catchmentResMode: CatchmentResourceMode;
  setCatchmentResMode: (m: CatchmentResourceMode) => void;
  onClose: () => void;
}) {
  const [chartW, setChartW] = useState(740);

  useEffect(() => {
    const update = () => setChartW(Math.max(280, Math.min(780, window.innerWidth - 96)));
    update();
    window.addEventListener('resize', update);
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('resize', update);
      window.removeEventListener('keydown', onKey);
    };
  }, [onClose]);

  const modal = (
    <div onClick={onClose} style={modalBackdrop}>
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          background: '#11161f',
          border: '1px solid rgba(203, 213, 225, 0.14)',
          borderRadius: 10,
          width: 'min(860px, 95vw)',
          maxHeight: '88dvh',
          display: 'flex',
          flexDirection: 'column',
          overflow: 'hidden',
          color: '#e2e8f0',
          boxShadow: '0 24px 60px rgba(0, 0, 0, 0.7)',
        }}
      >
        <div style={{
          display: 'flex', alignItems: 'center', gap: 10, padding: '12px 16px',
          borderBottom: '1px solid rgba(203, 213, 225, 0.08)', flexShrink: 0,
        }}>
          <span style={{ fontSize: 13.5, fontWeight: 600, color: '#f8fafc', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {title}
          </span>
          {canShowTiming && (
            <div style={{ display: 'inline-flex', gap: 4, marginLeft: 4 }}>
              <button type="button" onClick={() => setMode('timing')} style={panelTabBtn(mode === 'timing')}>Timing</button>
              <button type="button" onClick={() => setMode('resources')} style={panelTabBtn(mode === 'resources')}>Resources</button>
            </div>
          )}
          <button
            type="button"
            onClick={onClose}
            title="Close (Esc)"
            style={{
              marginLeft: 'auto', background: 'transparent', border: '1px solid rgba(203, 213, 225, 0.14)',
              borderRadius: 5, color: '#94a3b8', fontSize: 12, lineHeight: 1, padding: '4px 8px', cursor: 'pointer',
            }}
          >
            ✕
          </button>
        </div>
        <div style={{ overflowY: 'auto', padding: '16px 20px 20px', minHeight: 0 }}>
          {mode === 'timing' && points ? (
            <RunTrace points={points} app={isApp} width={chartW} height={240} />
          ) : (
            <ResourceChart
              pondId={pondId}
              runs={runs}
              width={chartW}
              expanded
              pondMode={pondResMode}
              onPondModeChange={setPondResMode}
              catchmentMode={catchmentResMode}
              onCatchmentModeChange={setCatchmentResMode}
            />
          )}
        </div>
      </div>
    </div>
  );

  return typeof document !== 'undefined' ? createPortal(modal, document.body) : null;
}

export function TracePanel({ compactMobile = false }: { compactMobile?: boolean } = {}) {
  const selectedPondId = useLiveStore((s) => s.selectedPondId);
  const selectedRippleId = useLiveStore((s) => s.selectedRippleId);
  const ripples = useLiveStore((s) => s.ripples);
  const ponds = useLiveStore((s) => s.ponds);
  const selectedPondRuns = useLiveStore((s) => s.selectedPondRuns);
  const selectedRipple = selectedRippleId ? ripples[selectedRippleId] : null;
  const pond = selectedPondId ? ponds[selectedPondId] : null;
  const active = selectedRipple || pond;
  const canShowTiming = !!active && !pond?.isSpout;

  const [mode, setMode] = useState<'timing' | 'resources'>('resources');
  const [pondResMode, setPondResMode] = useState<PondResourceMode>('runs');
  const [catchmentResMode, setCatchmentResMode] = useState<CatchmentResourceMode>('recent');
  const [expanded, setExpanded] = useState(false);

  // Date-range navigation (local day bounds → UTC ISO). Empty = the last RUN_CAP runs (selectedPondRuns);
  // a range fetches that window (capped) from the backend so a long history is navigable.
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [rangeRuns, setRangeRuns] = useState<PondRun[] | null>(null);
  const rangeActive = !!(from || to);
  const [rangeOpen, setRangeOpen] = useState(false); // the bounds sit behind the title row's "range" toggle
  const showRange = rangeOpen || rangeActive;

  // A selection change abandons a stale range and defaults appropriately.
  const [prevSel, setPrevSel] = useState(selectedPondId);
  if (selectedPondId !== prevSel) {
    setPrevSel(selectedPondId);
    setFrom('');
    setTo('');
    setRangeRuns(null);
    setRangeOpen(false);
    setMode(selectedPondId ? 'timing' : 'resources');
    setPondResMode(selectedPondId && ponds[selectedPondId]?.isApp ? 'trace' : 'runs');
  }

  const effectiveMode: 'timing' | 'resources' = canShowTiming ? mode : 'resources';

  useEffect(() => {
    if (!rangeActive || !selectedPondId) return;
    let cancelled = false;
    // datetime-local values are local wall-clock — toISOString converts to the UTC the backend stores.
    const iso = (v: string) => { const d = new Date(v); return v && !isNaN(d.getTime()) ? d.toISOString() : undefined; };
    fetchRuns({ pond: selectedPondId, lineage: false, ripples: true, limit: RUN_CAP, after: iso(from), before: iso(to) })
      .then((rows) => { if (!cancelled) setRangeRuns(rows.map(mapRun)); })
      .catch(() => { if (!cancelled) setRangeRuns([]); });
    return () => { cancelled = true; };
  }, [rangeActive, from, to, selectedPondId]);

  const source = (rangeActive ? rangeRuns ?? [] : selectedPondRuns).slice(0, RUN_CAP); // newest-first
  let title: string = 'Catchment · resources';
  let points: TracePoint[] | null = null;
  if (selectedRipple) {
    title = `${selectedRipple.name} · ${effectiveMode === 'timing' ? 'run timing' : 'resources'}`;
    points = rippleTrace(source, selectedRipple.name);
  } else if (pond) {
    title = `${pond.name} · ${effectiveMode === 'timing' ? (pond.isApp ? 'data timing' : 'run timing') : 'resources'}`;
    points = pondTrace(source);
  }

  const resourcePondId = pond && !pond.isSpout ? pond.id : null;

  return (
    <div style={{
      height: compactMobile ? 'auto' : '100%',
      display: 'flex',
      flexDirection: 'column',
      padding: compactMobile ? 0 : 14,
      boxSizing: 'border-box',
      overflowY: compactMobile ? 'visible' : 'auto',
      background: compactMobile ? 'transparent' : '#0b0e14',
      fontFamily: SANS,
    }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 8, flexShrink: 0 }}>
        {canShowTiming ? (
          <div style={{ display: 'inline-flex', gap: 4 }}>
            <button type="button" onClick={() => setMode('timing')} style={panelTabBtn(effectiveMode === 'timing')}>Timing</button>
            <button type="button" onClick={() => setMode('resources')} style={panelTabBtn(effectiveMode === 'resources')}>Resources</button>
          </div>
        ) : (
          <span style={{ fontSize: 10.5, fontWeight: 600, color: '#94a3b8', letterSpacing: '0.06em', textTransform: 'uppercase' }}>
            Catchment · Resources
          </span>
        )}
        <span style={{ flex: 1 }} />
        {effectiveMode === 'timing' && points && (
          <span style={{ fontSize: 10, fontFamily: MONO, color: '#64748b', whiteSpace: 'nowrap' }}>
            {rangeActive ? `${points.length}` : `${points.length}`}
          </span>
        )}
        {effectiveMode === 'timing' && active && (
          <button
            type="button"
            onClick={() => setRangeOpen((v) => !v)}
            disabled={rangeActive}
            title={rangeActive ? 'Clear the bounds to hide the range' : 'Show runs from a time range'}
            style={{ background: 'transparent', border: 'none', padding: 0, fontSize: 10.5, fontFamily: SANS, fontWeight: 500,
                     color: showRange ? THEME_BRAND : '#7e8ea3', cursor: rangeActive ? 'default' : 'pointer' }}
          >
            range
          </button>
        )}
        <button
          type="button"
          onClick={() => setExpanded(true)}
          title="Expand chart"
          aria-label="Expand chart"
          style={{
            display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
            width: 22, height: 22, borderRadius: 5,
            background: 'rgba(203, 213, 225, 0.05)',
            border: '1px solid rgba(203, 213, 225, 0.12)',
            color: '#94a3b8', cursor: 'pointer', flexShrink: 0,
          }}
        >
          <ExpandIcon />
        </button>
      </div>
      {effectiveMode === 'timing' && active && showRange && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4, marginBottom: 8 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            <span style={{ width: 26, fontSize: 10, color: '#52525b' }}>from</span>
            <input type="datetime-local" step="1" value={from} max={to || undefined}
                   onChange={(e) => setFrom(e.target.value)} style={dateInput} />
            <ClearX active={!!from} onClick={() => setFrom('')} title="Clear the from bound" />
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            <span style={{ width: 26, fontSize: 10, color: '#52525b' }}>to</span>
            <input type="datetime-local" step="1" value={to} min={from || undefined}
                   onChange={(e) => setTo(e.target.value)} style={dateInput} />
            <ClearX active={!!to} onClick={() => setTo('')} title="Clear the to bound" />
          </div>
        </div>
      )}
      {effectiveMode === 'timing' && points ? (
        <>
          <RunTrace points={points} app={!selectedRipple && !!pond?.isApp} width={compactMobile ? 280 : 256} />
          {showRange && !rangeActive && selectedPondRuns.length > RUN_CAP && (
            <div style={{ fontSize: 10, color: '#3f3f46', marginTop: 4 }}>Set a bound for older runs.</div>
          )}
        </>
      ) : (
        <ResourceChart
          pondId={resourcePondId}
          runs={source}
          width={compactMobile ? 280 : 256}
          pondMode={pondResMode}
          onPondModeChange={setPondResMode}
          catchmentMode={catchmentResMode}
          onCatchmentModeChange={setCatchmentResMode}
        />
      )}
      {expanded && (
        <ChartModal
          title={title}
          mode={effectiveMode}
          setMode={setMode}
          canShowTiming={canShowTiming}
          pondId={resourcePondId}
          points={points}
          isApp={!selectedRipple && !!pond?.isApp}
          runs={source}
          pondResMode={pondResMode}
          setPondResMode={setPondResMode}
          catchmentResMode={catchmentResMode}
          setCatchmentResMode={setCatchmentResMode}
          onClose={() => setExpanded(false)}
        />
      )}
    </div>
  );
}

// Default Sidebar overview when nothing is selected: terse Catchment health + 1-click jump links.
function CatchmentOverview() {
  const ponds = useLiveStore((s) => s.ponds);
  const pondViews = useLiveStore((s) => s.pondViews);
  const refreshes = useLiveStore((s) => s.refreshes);
  const taps = useLiveStore((s) => s.taps);
  const jumpToPond = useLiveStore((s) => s.jumpToPond);

  const pondList = useMemo(() => Object.values(ponds), [ponds]);
  const pipelines = useMemo(() => computePipelines(ponds), [ponds]);

  const active = useMemo(() => {
    const failed: Pond[] = [];
    const blocked: Pond[] = [];
    const running: Pond[] = [];
    for (const p of pondList) {
      const st = pondViews[p.id]?.status;
      if (st === 'failed' || st === 'killed') failed.push(p);
      else if (st === 'blocked') blocked.push(p);
      else if (st === 'running') running.push(p);
    }
    return { failed, blocked, running };
  }, [pondList, pondViews]);

  const scheduled = useMemo(() => {
    const out: { pond: Pond; label: string }[] = [];
    for (const p of pondList) {
      for (const r of refreshes[p.id] ?? []) out.push({ pond: p, label: r.name });
      for (const t of taps[p.id] ?? []) out.push({ pond: p, label: `Tap: ${t.name}` });
    }
    return out;
  }, [pondList, refreshes, taps]);

  const jumpRow = (p: Pond, dotColor: string, right?: string) => (
    <button
      key={`${p.id}-${right ?? ''}`}
      type="button"
      className="ds-link-row"
      onClick={() => jumpToPond(p.id)}
      style={{
        width: '100%', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8,
        padding: '5px 7px', margin: '0 -7px 2px', borderRadius: 6, border: 'none', background: 'transparent',
        color: '#d4d4d8', cursor: 'pointer', fontSize: 12, fontFamily: SANS, textAlign: 'left',
      }}
    >
      <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
        <span style={{ width: 6, height: 6, borderRadius: '50%', background: dotColor, flexShrink: 0 }} />
        <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', fontWeight: 500 }}>{p.name}</span>
      </span>
      {right && <span style={{ fontSize: 10.5, fontFamily: MONO, color: '#71717a', flexShrink: 0 }}>{right}</span>}
    </button>
  );

  if (pondList.length === 0) {
    return <div style={{ fontSize: 12, color: '#71717a', lineHeight: 1.6 }}>No Ponds deployed yet.</div>;
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
        <div style={{ background: '#111114', border: '1px solid rgba(255,255,255,0.07)', borderRadius: 8, padding: '8px 10px' }}>
          <div style={{ fontSize: 10, color: '#71717a', textTransform: 'uppercase', letterSpacing: '0.06em' }}>Ponds</div>
          <div style={{ fontSize: 18, fontWeight: 600, fontFamily: MONO, color: '#fafafa', marginTop: 2 }}>{pondList.length}</div>
        </div>
        <div style={{ background: '#111114', border: '1px solid rgba(255,255,255,0.07)', borderRadius: 8, padding: '8px 10px' }}>
          <div style={{ fontSize: 10, color: '#71717a', textTransform: 'uppercase', letterSpacing: '0.06em' }}>Pipelines</div>
          <div style={{ fontSize: 18, fontWeight: 600, fontFamily: MONO, color: '#fafafa', marginTop: 2 }}>{pipelines.length}</div>
        </div>
      </div>

      {(active.failed.length > 0 || active.blocked.length > 0) && (
        <div>
          <Label>Attention</Label>
          {active.failed.map((p) => jumpRow(p, THEME_DANGER, 'failed'))}
          {active.blocked.map((p) => jumpRow(p, THEME_BLOCKED, 'blocked'))}
        </div>
      )}

      {active.running.length > 0 && (
        <div>
          <Label>Running</Label>
          {active.running.map((p) => jumpRow(p, THEME_BRAND, 'running'))}
        </div>
      )}

      {scheduled.length > 0 && (
        <div>
          <Label>Active Refreshes & Taps</Label>
          {scheduled.slice(0, 10).map((s) => jumpRow(s.pond, THEME_DEMAND, s.label))}
        </div>
      )}

      <div style={{ fontSize: 11.5, color: '#52525b', lineHeight: 1.5, borderTop: '1px solid rgba(255,255,255,0.06)', paddingTop: 12 }}>
        Click a Pond to inspect, right-click for quick actions, or press <code style={{ fontFamily: MONO, color: '#a1a1aa' }}>/</code> to jump.
      </div>
    </div>
  );
}

// Detailed telemetry for the selected Pond (kept off the canvas node face to keep the DAG scannable).
function PondStatsGrid({ pondId, runs }: { pondId: string; runs: PondRun[] }) {
  const view = useLiveStore((s) => s.pondViews[pondId]);
  const info = useLiveStore((s) => s.pondInfo[pondId]);
  const running = view?.status === 'running';
  const now = useNow(running);
  if (!view) return null;

  const activeRun = running ? runs.find((r) => r.status === 'running' && r.startedAt) : null;
  const elapsedMs = activeRun?.startedAt ? Math.max(0, now - parseTs(activeRun.startedAt)) : null;
  const elapsedText = elapsedMs !== null ? `${(elapsedMs / 1000).toFixed(elapsedMs < 10_000 ? 1 : 0)}s` : null;
  const statusAccent = stateColor(view);
  const inFlight = Math.max(0, view.runsStarted - view.runsCompleted);

  const cell: React.CSSProperties = {
    background: '#111114',
    border: '1px solid rgba(255, 255, 255, 0.07)',
    borderRadius: 7,
    padding: '7px 9px',
    minWidth: 0,
  };
  const kLabel: React.CSSProperties = {
    fontSize: 9.5,
    fontWeight: 600,
    color: '#71717a',
    textTransform: 'uppercase',
    letterSpacing: '0.06em',
    marginBottom: 3,
  };
  const val: React.CSSProperties = {
    fontSize: 12,
    fontFamily: MONO,
    color: '#e4e4e7',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
  };

  return (
    <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 6, marginTop: 10 }}>
      <div style={cell}>
        <div style={kLabel}>Status</div>
        <div style={{ ...val, color: view.status === 'idle' ? '#a1a1aa' : statusAccent, fontWeight: 600 }}>
          {view.status}{elapsedText ? ` · ${elapsedText}` : ''}
        </div>
      </div>
      <div style={cell}>
        <div style={kLabel}>Freshness</div>
        <div style={val}>
          <FreshnessAge ts={view.endF} suffix=" old" />
        </div>
      </div>
      <div style={cell}>
        <div style={kLabel}>Runs</div>
        <div style={val}>
          {view.runsCompleted}{inFlight > 0 ? ` (+${inFlight})` : ''}
        </div>
      </div>
      <div style={cell}>
        <div style={kLabel}>Demand</div>
        <div style={{ ...val, color: view.demandF !== null ? THEME_DEMAND : '#52525b' }}>
          {view.demandF !== null ? <>≤<FreshnessAge ts={view.demandF} /></> : 'none'}
        </div>
      </div>
      {info?.memory && (info.memory.effectiveBytes != null || info.memory.slots > 0) && (
        <div style={{ ...cell, gridColumn: '1 / -1', display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
          <span style={{ ...kLabel, marginBottom: 0 }}>Memory</span>
          <span style={{ ...val, fontSize: 11, color: '#cbd5e1' }}>
            {info.memory.effectiveBytes != null
              ? formatBytes(info.memory.effectiveBytes)
              : info.memory.slotBytes
                ? formatBytes(info.memory.slots * info.memory.slotBytes)
                : 'default'}
            {info.memory.of > 0 && (
              <span style={{ color: '#64748b' }}>
                {' · '}
                {info.memory.slots > 0
                  ? `${formatSlots(info.memory.slots)}/${info.memory.of} held`
                  : `${formatSlots(info.memory.need)}/${info.memory.of} slots`}
              </span>
            )}
          </span>
        </div>
      )}
    </div>
  );
}

export function Sidebar({ mobile = false, short = false }: { mobile?: boolean; short?: boolean }) {
  const ponds = useLiveStore((s) => s.ponds);
  const ripples = useLiveStore((s) => s.ripples);
  const pondViews = useLiveStore((s) => s.pondViews);
  const rippleViews = useLiveStore((s) => s.rippleViews);
  const pondInfo = useLiveStore((s) => s.pondInfo);
  const selectedPondRuns = useLiveStore((s) => s.selectedPondRuns);

  const selectedPondId = useLiveStore((s) => s.selectedPondId);
  const selectedRippleId = useLiveStore((s) => s.selectedRippleId);
  const jumpToPond = useLiveStore((s) => s.jumpToPond);
  const jumpToRipple = useLiveStore((s) => s.jumpToRipple);
  const openDataViewer = useLiveStore((s) => s.openDataViewer);

  const wake = useLiveStore((s) => s.wake);
  const sleep = useLiveStore((s) => s.sleep);
  const force = useLiveStore((s) => s.force);
  const kill = useLiveStore((s) => s.kill);
  const clearFailure = useLiveStore((s) => s.clearFailure);

  const accessLevel = useLiveStore((s) => s.accessLevel);
  const canDemand = atLeast(accessLevel, 'demand');
  const canControl = atLeast(accessLevel, 'full');

  const [optionsOpen, setOptionsOpen] = useState(false);

  const selectedPond = selectedPondId ? ponds[selectedPondId] : null;
  const selectedRipple = selectedRippleId ? ripples[selectedRippleId] : null;
  const isInlet = selectedPond ? selectedPond.sources.length === 0 : false;
  const selectedInfo = selectedPondId ? pondInfo[selectedPondId] : undefined;
  const halted = !!selectedInfo && (selectedInfo.isFailed || selectedInfo.isKilled || selectedInfo.isBlocked);

  const [collapsed, setCollapsed] = useState(true);
  const selectionKey = selectedRippleId ?? selectedPondId;
  const [prevSelectionKey, setPrevSelectionKey] = useState(selectionKey);
  if (selectionKey !== prevSelectionKey) {
    setPrevSelectionKey(selectionKey);
    setOptionsOpen(false);
    if ((mobile || short) && selectionKey) setCollapsed(false);
  }

  const headerContext = selectedRipple
    ? `${ponds[selectedRipple.pondId]?.name ?? ''} / ${selectedRipple.name}`
    : selectedPond?.name ?? null;


  const content = (
    <>
      {!selectedPond && !selectedRipple && (
        <>
          <CatchmentOverview />
          {mobile && (
            <Section>
              <TracePanel compactMobile />
            </Section>
          )}
        </>
      )}

      {/* App selected: its own panel (header, instance, Refresh, Restart/Kill). */}
      {selectedPond && !selectedRippleId && selectedPond.isApp && (
        <AppPanel pond={selectedPond} canDemand={canDemand} canControl={canControl} onOptions={() => setOptionsOpen(true)}
                  mobile={!!mobile} />
      )}

      {/* Pond selected */}
      {selectedPond && !selectedRippleId && !selectedPond.isApp && (
        <>
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4 }}>
              {selectedPond.dbt && <DbtIcon size={18} />}
              <span style={{ fontSize: 17, fontWeight: 600, color: '#fafafa', letterSpacing: '-0.02em', lineHeight: 1.25, wordBreak: 'break-word', minWidth: 0 }}>
                {selectedPond.isSpout
                  ? selectedPond.name.split('#').slice(1).join('#') || selectedPond.name
                  : selectedPond.name}
              </span>
            </div>
            <div style={{ fontSize: 11, fontFamily: MONO, color: '#71717a' }}>
              {selectedPond.isSpout ? 'egress' : (pondInfo[selectedPond.id]?.kind ?? 'pond')}
              {!selectedPond.isSpout && (
                <>
                  <span style={{ color: '#3f3f46' }}> · </span>
                  v<span style={{ color: '#a1a1aa' }}>{pondInfo[selectedPond.id]?.version ?? '—'}</span>
                </>
              )}
            </div>

            {!selectedPond.isSpout && <PondStatsGrid pondId={selectedPond.id} runs={selectedPondRuns} />}

            {!selectedPond.isSpout && (selectedInfo?.hasTables || selectedInfo?.hasObjects) && (
              <button
                type="button"
                onClick={() => openDataViewer(selectedPond.id)}
                style={{
                  marginTop: 10,
                  width: '100%',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  gap: 8,
                  background: `${THEME_BRAND}14`,
                  border: `1px solid ${THEME_BRAND}55`,
                  borderRadius: 6,
                  padding: '8px 12px',
                  color: THEME_BRAND,
                  fontSize: 12,
                  fontWeight: 600,
                  cursor: 'pointer',
                  fontFamily: SANS,
                }}
              >
                <TableIcon /> View Data
              </button>
            )}
          </div>

          {/* A Spout is a real node but its surface is its own (egress destination + the standing-Wake
              control), so it replaces the Pond's Refresh/Control/Windows sections. */}
          {selectedPond.isSpout ? (
            <SpoutPanel pond={selectedPond} canControl={canControl} />
          ) : (
          <>

          {/* Refresh immediately after View Data so it is right there on tap (especially on mobile). */}
          <Section>
            <Label>Refresh</Label>
            {halted ? (
              <StatusBox info={selectedInfo!} ponds={ponds} canControl={canControl} />
            ) : (
              <RefreshEditor pond={selectedPond} canDemand={canDemand} />
            )}
          </Section>

          {selectedPond.sources.length > 0 && (
            <Section>
              <Label>Sources</Label>
              {selectedPond.sources.map((sid) => {
                const sv = pondViews[sid];
                return (
                  <button
                    key={sid}
                    type="button"
                    className="ds-link-row"
                    onClick={() => jumpToPond(sid)}
                    style={{
                      width: '100%', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8,
                      fontSize: 12, color: '#d4d4d8', background: 'transparent', border: 'none', borderRadius: 5,
                      padding: '4px 6px', margin: '0 -6px 2px', cursor: 'pointer', fontFamily: SANS, textAlign: 'left',
                    }}
                  >
                    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                      <span style={{ width: 6, height: 6, borderRadius: '50%', background: sv && sv.status !== 'idle' ? stateColor(sv) : '#3f3f46', flexShrink: 0 }} />
                      <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{ponds[sid]?.name ?? sid}</span>
                    </span>
                    <span style={{ fontFamily: MONO, fontSize: 10.5, color: '#71717a', flexShrink: 0 }}>
                      <FreshnessAge ts={sv?.endF ?? 0} />
                    </span>
                  </button>
                );
              })}
            </Section>
          )}

          {/* Windows (Inlet ponds only) */}
          {isInlet && (
            <Section>
              <Label>Windows</Label>
              <WindowEditor pond={selectedPond} readOnly={!canControl} />
            </Section>
          )}

          {/* Control: Force/Wake (go) and Sleep/Kill (stop) lifecycle on the Duck. Full only. */}
          {canControl && (
          <Section>
            <Label>Control</Label>
            <div style={quadRow}>
              {/* Two colours paired: the go-pair (Force/Wake) green, the stop-pair (Sleep/Kill) red. */}
              <Btn block onClick={() => force(selectedPond.id)} color={THEME_SUCCESS}>Force</Btn>
              <Btn block onClick={() => wake(selectedPond.id)} color={THEME_SUCCESS}>Wake</Btn>
              <Btn block onClick={() => sleep(selectedPond.id)} color={THEME_DANGER}>Sleep</Btn>
              <Btn block onClick={() => kill(selectedPond.id)} color={THEME_DANGER}>Kill</Btn>
            </div>
            {/* Rebuild / Reset / Remove are collection-oriented — do them via Options → Pond Actions. */}
          </Section>
          )}

          {/* Failure clearing stays visible (the remediation). The retry *budgets* moved to Options; the
              failure reason is shown above (Refresh StatusBox) and in Run Detail for every level. */}
          {canControl && selectedInfo?.isFailed && (
          <Section>
            <Label>Failure</Label>
            <Btn onClick={() => clearFailure(selectedPond.id)} color={THEME_SUCCESS}>Clear Failure</Btn>
          </Section>
          )}

          {/* Rarely-needed config lives behind Options: retry budgets, Compute, Spouts, Alerts, Lineage. */}
          <div style={{ borderTop: '1px solid #27272a', marginTop: 14, paddingTop: 14 }}>
            <button
              onClick={() => setOptionsOpen(true)}
              style={{
                width: '100%', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8,
                background: '#1a1a1f', border: '1px solid #3f3f46', borderRadius: 6, padding: '8px 12px',
                color: '#a1a1aa', fontSize: 12, fontWeight: 600, cursor: 'pointer', fontFamily: 'inherit',
              }}
            >
              ⚙ Options
            </button>
          </div>

          {/* Desktop shows run timing & resources in the bottom-right quadrant (TracePanel); mobile keeps it here. */}
          {mobile && (
            <Section>
              <TracePanel compactMobile />
            </Section>
          )}

          </>
          )}
        </>
      )}

      {/* Ripple selected */}
      {selectedRipple && (
        <>
          <div>
            <Label>Ripple</Label>
            <div style={{ fontSize: 16, fontWeight: 600, color: '#fafafa', marginBottom: 6 }}>{selectedRipple.name}</div>
            <div style={{ fontSize: 11.5, color: '#71717a', marginBottom: 10, lineHeight: 1.7 }}>
              <div>
                in{' '}
                <button
                  type="button"
                  onClick={() => jumpToPond(selectedRipple.pondId)}
                  style={{ background: 'none', border: 'none', padding: 0, color: THEME_BRAND, cursor: 'pointer', font: 'inherit' }}
                >
                  {ponds[selectedRipple.pondId]?.name ?? selectedRipple.pondId}
                </button>
              </div>
              <div style={{ fontFamily: MONO, fontSize: 11 }}>
                Runs: <span style={{ color: '#d4d4d8' }}>{rippleViews[selectedRipple.id]?.runsCompleted ?? 0}</span>
                <span style={{ color: '#3f3f46' }}> · </span>
                fresh <span style={{ color: '#d4d4d8' }}><FreshnessAge ts={rippleViews[selectedRipple.id]?.endF ?? 0} /></span> old
              </div>
            </div>

            {selectedRipple.parents.length > 0 && (
              <div style={{ marginBottom: 4 }}>
                <Label>Parents</Label>
                {selectedRipple.parents.map((pid) => (
                  <button
                    key={pid}
                    type="button"
                    className="ds-link-row"
                    onClick={() => jumpToRipple(pid)}
                    style={{
                      width: '100%', display: 'block', fontSize: 12, color: '#d4d4d8', background: 'transparent',
                      border: 'none', borderRadius: 5, padding: '4px 6px', margin: '0 -6px 2px', cursor: 'pointer',
                      fontFamily: SANS, textAlign: 'left',
                    }}
                  >
                    {ripples[pid]?.name ?? pid}
                  </button>
                ))}
              </div>
            )}
          </div>

          {mobile && (
            <Section>
              <RunTrace points={rippleTrace(selectedPondRuns.slice(0, RUN_CAP), selectedRipple.name)} />
            </Section>
          )}
        </>
      )}

      {/* Options modal — the moved config sections (regular Ponds only; a Spout has its own lean panel). */}
      {selectedPond && !selectedPond.isSpout && !selectedRippleId && optionsOpen && (
        <PondOptionsModal pond={selectedPond} canControl={canControl} onClose={() => setOptionsOpen(false)} />
      )}
    </>
  );

  if (mobile) {
    return (
      <div
        className="ds-sidebar"
        style={{
          background: '#0b0e14',
          borderTop: '1px solid rgba(203, 213, 225, 0.1)',
          flexShrink: 0,
          display: 'flex',
          flexDirection: 'column',
          maxHeight: '46dvh',
          color: '#e4e4e7',
          fontFamily: SANS,
        }}
      >
        <div
          onClick={() => setCollapsed((v) => !v)}
          style={{ display: 'flex', alignItems: 'center', padding: '9px 14px', cursor: 'pointer', userSelect: 'none', flexShrink: 0 }}
        >
          <span style={{ fontSize: 11, fontWeight: 600, color: '#a1a1aa', letterSpacing: '0.06em', textTransform: 'uppercase' }}>
            {collapsed ? '▸' : '▾'} Catchment
            {headerContext && <span style={{ color: '#71717a', fontWeight: 400, marginLeft: 8, textTransform: 'none', letterSpacing: 0 }}>{headerContext}</span>}
          </span>
        </div>
        {!collapsed && <div style={{ overflowY: 'auto', padding: '0 14px 14px' }}>{content}</div>}
      </div>
    );
  }

  const fold = { background: 'transparent', border: 'none', color: '#a1a1aa', fontSize: 18, cursor: 'pointer',
    fontFamily: SANS, padding: '6px 10px' } as const;
  if (short && collapsed) {
    return (
      <div
        onClick={() => setCollapsed(false)}
        title="Show the sidebar"
        style={{ width: 30, minWidth: 30, background: '#0d0d10', borderLeft: '1px solid rgba(255, 255, 255, 0.08)', cursor: 'pointer',
          display: 'flex', justifyContent: 'center', paddingTop: 10 }}
      >
        <span style={{ ...fold, padding: 0 }}>‹</span>
      </div>
    );
  }

  return (
    <div
      className="ds-sidebar"
      style={{
        position: 'relative',
        width: 320,
        minWidth: 320,
        background: '#0b0e14',
        borderLeft: '1px solid rgba(203, 213, 225, 0.1)',
        padding: 18,
        display: 'flex',
        flexDirection: 'column',
        overflowY: 'auto',
        color: '#e4e4e7',
        fontFamily: SANS,
      }}
    >
      {short && (
        <button onClick={() => setCollapsed(true)} title="Hide the sidebar"
                style={{ ...fold, position: 'absolute', top: 6, right: 6 }}>›</button>
      )}
      {content}
    </div>
  );
}
