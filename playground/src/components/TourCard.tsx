'use client';

import { useEffect, useRef } from 'react';
import { usePlaygroundStore, THEME_BRAND } from '@/lib/store';
import { useIsMobile, useIsShort } from '@/lib/useIsMobile';
import { useModeStore } from '@/lib/mode';
import { NextChoices } from './NextChoices';
import { revealSoon } from '@/lib/reveal';
import { useTourStore } from '@/lib/tour';
import { TOUR_STEPS, CHAPTER_TITLES } from '@/lib/tourSteps';
import { initialTourMode } from '@/lib/tourStorage';

// The tour's card. On desktop and tablets it floats over the bottom-left of the canvas, clear of the
// sidebar. On a phone it spans the screen: above the bottom sheet when the step points at a sidebar
// control, at the bottom otherwise. On a short screen (a phone in landscape) it's a flat bar along the
// bottom of the canvas, so the graph keeps most of the height.

const SANS = 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';
const MONO = 'ui-monospace, SFMono-Regular, Menlo, monospace';

// `backticks` → code, **double asterisks** → bold.
function Copy({ text }: { text: string }) {
  return (
    <>
      {text.split('`').map((part, i) =>
        i % 2 ? (
          <code key={i} style={{ fontFamily: MONO, fontSize: '0.9em', color: '#e4e4e7', background: '#18181d', border: '1px solid rgba(255, 255, 255, 0.08)', borderRadius: 4, padding: '1px 5px' }}>
            {part}
          </code>
        ) : (
          part.split('**').map((bit, j) => (j % 2 ? <strong key={`${i}-${j}`} style={{ color: '#fafafa', fontWeight: 600 }}>{bit}</strong> : bit))
        )
      )}
    </>
  );
}

function Button({
  onClick,
  children,
  primary = false,
  quiet = false,
  block = false,
  testId,
}: {
  onClick: () => void;
  children: React.ReactNode;
  primary?: boolean;
  quiet?: boolean;
  block?: boolean; // fill a column; a long label wraps instead of widening it
  testId?: string;
}) {
  return (
    <button
      onClick={onClick}
      data-testid={testId}
      style={{
        minHeight: 44,
        width: block ? '100%' : undefined,
        padding: quiet ? '0 6px' : block ? '6px 10px' : '0 14px',
        lineHeight: block ? 1.25 : undefined,
        borderRadius: 7,
        fontSize: quiet ? 12 : 13,
        fontWeight: 600,
        cursor: 'pointer',
        fontFamily: 'inherit',
        whiteSpace: block ? 'normal' : 'nowrap',
        background: primary ? THEME_BRAND : quiet ? 'transparent' : '#18181d',
        color: primary ? '#0a0a0c' : quiet ? '#71717a' : '#e4e4e7',
        border: primary ? `1px solid ${THEME_BRAND}` : quiet ? '1px solid transparent' : '1px solid rgba(255, 255, 255, 0.12)',
      }}
    >
      {children}
    </button>
  );
}

// Progress through a wait, paced by its measured typical duration: linear to 90% at the expected
// time, then creeping towards the end, so a slow wait never looks finished or frozen.
function WaitProgress() {
  const wait = useTourStore((t) => t.wait);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!wait) return;
    let raf = 0;
    const frame = (now: number) => {
      const x = (now - wait.startedAt) / wait.expectedMs;
      const p = x < 0.9 ? x : 0.9 + 0.09 * (1 - Math.exp(-(x - 0.9) * 2));
      if (ref.current) ref.current.style.width = `${(Math.max(0, p) * 100).toFixed(2)}%`;
      raf = requestAnimationFrame(frame);
    };
    raf = requestAnimationFrame(frame);
    return () => cancelAnimationFrame(raf);
  }, [wait]);
  return (
    <div
      ref={ref}
      data-testid="tour-progress"
      role="progressbar"
      aria-label="Waiting for the simulation"
      style={{ position: 'absolute', left: 0, bottom: 0, height: 3, width: 0, background: THEME_BRAND }}
    />
  );
}

let firstLoadDone = false;


// The card's edge, given per side (see the panel style).
const EDGE = '1px solid rgba(255, 255, 255, 0.12)';
export function TourCard() {
  const isMobile = useIsMobile();
  const short = useIsShort() && !isMobile;
  const phase = useTourStore((t) => t.phase);
  const index = useTourStore((t) => t.index);
  const waitLabel = useTourStore((t) => t.waitLabel);
  const speed = usePlaygroundStore((s) => s.speed);
  const lastAdvance = useTourStore((t) => t.lastAdvance);
  const collapsed = useTourStore((t) => t.collapsed);
  const tour = useTourStore.getState;
  const cardRef = useRef<HTMLDivElement>(null);

  // First load: start (?tour=1), offer (first visit) or stay quiet. Once per page load: switching back from
  // Trickle mode remounts this card.
  useEffect(() => {
    if (firstLoadDone) return;
    firstLoadDone = true;
    const mode = initialTourMode(window.location.search);
    if (mode === 'start') tour().start();
    else if (mode === 'prompt') tour().offer();
  }, [tour]);

  const step = TOUR_STEPS[index];
  // The flat bar on a short screen, except for the last card: its choices need the full layout.
  const flat = short && !step.choices;

  // Move focus to the card when it opens, and bring the outlined control into view.
  useEffect(() => {
    if (phase !== 'step' && phase !== 'prompt' && phase !== 'confirm') return;
    cardRef.current?.focus({ preventScroll: true });
    if (phase !== 'step' || !step.target?.control) return;
    const timers: ReturnType<typeof setTimeout>[] = [];
    revealSoon(`[data-tour="${step.target.control}"]`, (ms, fn) => void timers.push(setTimeout(fn, ms)));
    return () => timers.forEach(clearTimeout);
  }, [phase, index, step]);

  // Escape skips; the arrow keys move. Typing in the sidebar's inputs is left alone.
  useEffect(() => {
    if (phase === 'off') return;
    const onKey = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement | null;
      if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable)) return;
      const t = tour();
      if (e.key === 'Escape') {
        if (t.phase === 'prompt' || t.phase === 'confirm') t.decline();
        else t.skip();
      } else if (e.key === 'ArrowRight' && t.phase === 'step') {
        t.primary();
      } else if (e.key === 'ArrowLeft' && t.phase === 'step') {
        t.back();
      } else if (e.key === 'ArrowRight' && t.phase === 'waiting') {
        t.hurry();
      } else return;
      e.preventDefault();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [phase, tour]);

  // On a phone, while the card (or the waiting pill) sits at the bottom of the screen, publish how much of it
  // it covers as --ds-tour-inset: the bottom sheet adds that much scroll space under its content, so a control the
  // tour points at can be scrolled clear of the card (revealSoon does that when a step or wait opens).
  const inset = useRef('0px');
  useEffect(() => {
    const card = document.getElementById('ds-tour-card');
    const r = card?.getBoundingClientRect();
    const atBottom = !!r && isMobile && r.bottom > window.innerHeight / 2;
    const next = atBottom ? `${Math.ceil(window.innerHeight - r!.top + 8)}px` : '0px';
    if (next !== inset.current) {
      inset.current = next;
      document.documentElement.style.setProperty('--ds-tour-inset', next);
    }
  });
  useEffect(() => () => document.documentElement.style.setProperty('--ds-tour-inset', '0px'), []);

  // The action buttons re-render with the store, so a done action shows as Next.
  const actionDone = usePlaygroundStore((s) => (step.action ? step.action.done(s) : true));

  if (phase === 'off') return null;

  // On a phone, a step pointing at the sidebar puts the card at the top, so the sheet stays visible.
  const atTop = isMobile && phase === 'step' && !!step.target?.control;
  const anchor: React.CSSProperties = isMobile
    ? {
        position: 'fixed',
        left: 8,
        right: 8,
        ...(atTop
          ? { top: 'calc(8px + env(safe-area-inset-top))' }
          : { bottom: 'calc(8px + env(safe-area-inset-bottom))' }),
      }
    : flat
      ? { position: 'absolute', left: 0, right: 0, bottom: 0 }
      : short
        ? // The last card on a short screen: wide, and no taller than the canvas (it scrolls if it must).
          { position: 'absolute', left: 56, right: 16, bottom: 8, maxWidth: 560, maxHeight: 'calc(100% - 16px)', overflowY: 'auto' }
        : { position: 'absolute', left: 56, bottom: 16, width: 320 };
  const panel: React.CSSProperties = {
    ...anchor,
    zIndex: 50,
    background: '#111114',
    // Each side separately (no `border` shorthand): the flat bar drops its bottom edge, and React warns when a
    // longhand is removed while the shorthand stays.
    borderTop: EDGE,
    borderLeft: EDGE,
    borderRight: EDGE,
    borderBottom: flat ? 'none' : EDGE,
    borderRadius: flat ? '12px 12px 0 0' : 12,
    boxShadow: flat ? '0 -8px 28px rgba(0, 0, 0, 0.6)' : '0 16px 40px rgba(0, 0, 0, 0.6)',
    color: '#e4e4e7',
    fontFamily: SANS,
    outline: 'none',
  };

  if (phase === 'waiting') {
    return (
      <div id="ds-tour-card" data-testid="tour-pill" role="status" style={{ ...panel, padding: '4px 4px 4px 14px', overflow: 'hidden' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <span style={{ flex: 1, fontSize: 12, color: '#a1a1aa' }}>{`${waitLabel ?? 'Running'}…`}</span>
          <span data-testid="tour-speed" style={{ fontSize: 11, color: speed > 1 ? THEME_BRAND : '#71717a', whiteSpace: 'nowrap' }}>
            {speed > 1 ? `${speed}× speed` : 'real time'}
          </span>
          <Button onClick={() => tour().hurry()} testId="tour-hurry">
            Skip ahead
          </Button>
        </div>
        <WaitProgress />
      </div>
    );
  }

  if (phase === 'prompt' || phase === 'confirm') {
    const isPrompt = phase === 'prompt';
    return (
      <div
        id="ds-tour-card"
        ref={cardRef}
        tabIndex={-1}
        role="dialog"
        aria-label="Playground tour"
        data-testid={isPrompt ? 'tour-prompt' : 'tour-confirm'}
        style={{ ...panel, padding: 14 }}
      >
        <div style={{ fontSize: 14, fontWeight: 700, marginBottom: 6 }}>
          {isPrompt ? 'Want the 5-minute tour?' : 'Start the tour?'}
        </div>
        <div style={{ fontSize: 12, color: '#a1a1aa', lineHeight: 1.5, marginBottom: 12 }}>
          {isPrompt
            ? 'A short guided run through the example pipeline, in four chapters.'
            : 'The tour resets the Playground to the example pipeline, so your changes will be lost.'}
        </div>
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
          <Button onClick={() => tour().decline()} testId="tour-decline">
            {isPrompt ? 'Skip' : 'Cancel'}
          </Button>
          <Button primary onClick={() => tour().start()} testId="tour-start">
            {isPrompt ? 'Start' : 'Reset and start'}
          </Button>
        </div>
      </div>
    );
  }

  const chapterSteps = TOUR_STEPS.filter((s) => s.chapter === step.chapter);
  const position = chapterSteps.indexOf(step) + 1;
  const isLast = index === TOUR_STEPS.length - 1;
  const chapterEnd = !isLast && TOUR_STEPS[index + 1].chapter !== step.chapter;
  const chapterLabel = (
    <span style={{ fontSize: 10, fontWeight: 700, color: '#71717a', letterSpacing: '0.08em', textTransform: 'uppercase', whiteSpace: 'nowrap' }}>
      Chapter {step.chapter} · {position} of {chapterSteps.length}
    </span>
  );
  const backQuiet = index > 0 && (
    <Button quiet onClick={() => tour().back()} testId="tour-back">
      ‹ Back
    </Button>
  );
  const skip = !isLast && (
    <Button quiet onClick={() => tour().skip()} testId="tour-skip">
      Skip tour
    </Button>
  );
  // Phones and short screens can fold the card to a bar to see more of the graph.
  const canCollapse = isMobile || flat;
  const hide = canCollapse && (
    <Button quiet onClick={() => tour().setCollapsed(true)} testId="tour-hide">
      Hide ▾
    </Button>
  );
  if (canCollapse && collapsed) {
    return (
      <div
        id="ds-tour-card"
        role="dialog"
        aria-label="Playground tour"
        data-testid="tour-card"
        data-step={step.id}
        data-collapsed="true"
        style={{ ...panel, padding: '4px 4px 4px 14px' }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <span style={{ flex: 1, minWidth: 0, fontSize: 12, color: '#a1a1aa', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {step.title}
          </span>
          <Button onClick={() => tour().setCollapsed(false)} testId="tour-show">
            Show ▴
          </Button>
        </div>
      </div>
    );
  }
  const primaryLabel = isLast ? 'Close' : step.action && !actionDone ? step.action.label : chapterEnd ? 'Continue' : 'Next';

  return (
    <div
      id="ds-tour-card"
      ref={cardRef}
      tabIndex={-1}
      role="dialog"
      aria-label="Playground tour"
      data-testid="tour-card"
      data-step={step.id}
      data-last-advance={lastAdvance ?? undefined}
      // Header and buttons stay put; only the text scrolls if a phone runs out of height. Flat: one
      // full-width line on top, then text on the left and buttons on the right. That row never wraps
      // (the flat layout always has a canvas at least ~480 px wide), so the text takes the bar's capped
      // height and scrolls.
      style={{
        ...panel,
        padding: flat ? '8px 14px 8px' : '10px 14px 12px',
        display: 'flex',
        flexDirection: 'column',
        maxHeight: isMobile ? '60dvh' : flat ? '55dvh' : panel.maxHeight,
      }}
    >
      {flat ? (
        // Where we are, the chapter's title on its first step, and Skip. Skip keeps its 44 px tap area
        // without adding to the bar's height.
        <div style={{ flexShrink: 0, display: 'flex', alignItems: 'center', gap: 10, height: 20, marginBottom: 2 }}>
          {chapterLabel}
          {position === 1 && !step.intro && (
            <span style={{ minWidth: 0, fontSize: 11, color: THEME_BRAND, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {CHAPTER_TITLES[step.chapter]}
            </span>
          )}
          <span style={{ flex: 1 }} />
          {backQuiet}
          {hide}
          {skip}
        </div>
      ) : (
        <div style={{ flexShrink: 0, display: 'flex', alignItems: 'center', justifyContent: 'space-between', minHeight: 44, marginTop: -6 }}>
          {chapterLabel}
          <span style={{ display: 'flex', alignItems: 'center' }}>
            {hide}
            {skip}
          </span>
        </div>
      )}
      <div style={flat ? { flex: 1, minHeight: 0, display: 'flex', alignItems: 'stretch', gap: 16 } : { display: 'contents' }}>
        <div style={{ flex: 1, minWidth: 0, minHeight: 0, overflowY: 'auto' }}>
          {!flat && position === 1 && !step.intro && (
            <div style={{ fontSize: 11, color: THEME_BRAND, marginBottom: 4 }}>{CHAPTER_TITLES[step.chapter]}</div>
          )}
          <div aria-live="polite">
            <div style={{ fontSize: 15, fontWeight: 700, letterSpacing: '-0.01em', color: '#fafafa', marginBottom: 6 }}>{step.title}</div>
            {step.body && (
              <div style={{ fontSize: 13.5, color: '#c4c4cc', lineHeight: 1.55 }}>
                <Copy text={step.body} />
              </div>
            )}
            {step.suggestions && (
              <ul style={{ margin: '6px 0 0', paddingLeft: 18, listStyle: 'disc', fontSize: 13.5, color: '#c4c4cc', lineHeight: 1.55 }}>
                {step.suggestions.map((t) => (
                  <li key={t} style={{ marginBottom: 4 }}>
                    <Copy text={t} />
                  </li>
                ))}
              </ul>
            )}
            {step.footer && (
              <div style={{ fontSize: 13.5, color: '#c4c4cc', lineHeight: 1.55, marginTop: 6 }}>
                <Copy text={step.footer} />
              </div>
            )}
            {isLast && step.choices && (
              <div style={{ fontSize: 13, fontWeight: 600, color: THEME_BRAND, marginTop: 10 }}>
                Get your ducks in a row.
              </div>
            )}
          </div>
          {step.links && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 14, marginTop: 10, fontSize: 13 }}>
              {step.links.map((l) =>
                l.mode ? (
                  <button
                    key={l.label}
                    data-testid={`tour-mode-${l.mode}`}
                    onClick={() => {
                      tour().finish();
                      useModeStore.getState().setMode(l.mode!);
                    }}
                    style={{ color: THEME_BRAND, textDecoration: 'underline', background: 'none', border: 'none', padding: 0, font: 'inherit', cursor: 'pointer' }}
                  >
                    {l.label}
                  </button>
                ) : (
                  <a key={l.label} href={l.href} target="_blank" rel="noopener noreferrer" style={{ color: THEME_BRAND, textDecoration: 'underline' }}>
                    {l.label}
                  </a>
                ),
              )}
            </div>
          )}
        </div>
        {flat ? (
          // A narrow column: the main button, with Finish under it at a chapter's end. Back is in
          // the top line, so the text keeps nearly the whole width.
          <div style={{ flexShrink: 0, width: 120, alignSelf: 'flex-end', display: 'flex', flexDirection: 'column', gap: 6 }}>
            <Button primary block onClick={() => tour().primary()} testId="tour-next">
              {primaryLabel}
            </Button>
            {chapterEnd && (
              <Button block onClick={() => tour().finish()} testId="tour-finish">
                Finish
              </Button>
            )}
          </div>
        ) : step.choices ? (
          // The last step: the ways on, in place of the buttons.
          <div style={{ flexShrink: 0, display: 'flex', flexDirection: 'column', gap: 4, marginTop: 12 }}>
            <NextChoices
              choices={step.choices}
              event="tour_next"
              onClose={() => tour().finish()}
              testId={(c) => (c.mode ? `tour-mode-${c.mode}` : c.close ? 'tour-next' : `tour-next-${c.id}`)}
            />
            <div style={{ display: 'flex' }}>
              <Button quiet onClick={() => tour().back()} testId="tour-back">
                ‹ Back
              </Button>
            </div>
          </div>
        ) : (
          <div style={{ flexShrink: 0, display: 'flex', justifyContent: 'flex-end', alignItems: 'center', gap: 8, marginTop: 12 }}>
            {index > 0 && (
              <Button onClick={() => tour().back()} testId="tour-back">
                Back
              </Button>
            )}
            <span style={{ flex: 1 }} />
            {chapterEnd && (
              <Button onClick={() => tour().finish()} testId="tour-finish">
                Finish
              </Button>
            )}
            <Button primary onClick={() => tour().primary()} testId="tour-next">
              {primaryLabel}
            </Button>
          </div>
        )}
      </div>
    </div>
  );
}
