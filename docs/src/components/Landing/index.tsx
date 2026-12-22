import {useState, type ReactNode} from 'react';
import Link from '@docusaurus/Link';
import useBaseUrl from '@docusaurus/useBaseUrl';

import Story from './Story';
import styles from './styles.module.css';

interface DemoSlotProps {
  src: string;
  aspectRatio?: string;
  poster?: string;
}

function DemoSlot({src, aspectRatio = '16/9', poster}: DemoSlotProps): ReactNode {
  return (
    <figure className={styles.demo}>
      <div className={styles.demoFrame} style={{aspectRatio}}>
        <video className={styles.demoMedia} autoPlay loop muted playsInline poster={poster}>
          <source src={useBaseUrl(`${src}.webm`)} type="video/webm" />
          <source src={useBaseUrl(`${src}.mp4`)} type="video/mp4" />
          Your browser does not support the video tag.
        </video>
      </div>
    </figure>
  );
}

function Section({
  id,
  eyebrow,
  title,
  children,
}: {
  id?: string;
  eyebrow?: string;
  title?: string;
  children: ReactNode;
}): ReactNode {
  return (
    <section id={id} className={styles.section}>
      <div className={styles.sectionInner}>
        {eyebrow && <div className={styles.sectionEyebrow}>{eyebrow}</div>}
        {title && <h2 className={styles.sectionTitle}>{title}</h2>}
        {children}
      </div>
    </section>
  );
}

const PLAYGROUND = 'https://playground.duckstring.com';
const INSTALL_CMD = 'pip install duckstring';

function Hero(): ReactNode {
  const [copied, setCopied] = useState(false);

  const copyInstall = () => {
    if (typeof navigator !== 'undefined' && navigator.clipboard) {
      navigator.clipboard.writeText(INSTALL_CMD).then(() => {
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1800);
      }).catch(() => {});
    }
  };

  return (
    <header className={styles.hero}>
      <div className={styles.brandPill}>
        <img src={useBaseUrl('/img/logo-mark.svg')} alt="" className={styles.mark} />
        <span className={styles.brandName}>Duckstring</span>
        <span className={styles.brandTag}>Open source · Apache 2.0</span>
      </div>

      <h1 className={styles.headline}>Data pipelines and data apps, built on DuckDB.</h1>
      <p className={styles.subhead}>
        Versioned transformations, pull-based orchestration, incremental Z-set processing, a built-in catalog, and
        hosted data apps in one platform. Runs the same on a laptop, a single server, or across cloud compute.
      </p>

      <div className={styles.actionRow}>
        <Link className={styles.ctaPrimary} to="/quickstart">
          Quickstart →
        </Link>
        <Link className={styles.ctaSecondary} href={PLAYGROUND}>
          Interactive Playground →
        </Link>
      </div>

      <div className={styles.install}>
        <span className={styles.installPrompt} aria-hidden>
          $
        </span>
        <code className={styles.installCmd}>{INSTALL_CMD}</code>
        <button
          type="button"
          onClick={copyInstall}
          className={`${styles.copyBtn} ${copied ? styles.copyBtnDone : ''}`}
          aria-label="Copy install command"
        >
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
    </header>
  );
}

function WhatIsThis(): ReactNode {
  return (
    <Section eyebrow="Overview" title="Built for consistency, efficiency, flexibility, and scale.">
      <p className={styles.prose}>
        The world has been upsold on distributed computing. Data volumes into the terabytes fit comfortably on a single
        machine, where DuckDB is at its best. Duckstring is an open-source platform that gives DuckDB the structure a
        production data stack needs, from small local pipelines to large data apps.
      </p>
      <p className={styles.prose}>
        Duckstring runs the same on your laptop, a single cloud machine, or coordinating across cloud compute instances
        for heavier pipelines, so you can start small and scale up when you need to.
      </p>

      <div className={styles.payoffGrid}>
        <a className={styles.payoffCard} href="#upgrade">
          <div className={styles.payoffHeader}>
            <span className={styles.payoffTitle}>Modular Transformations</span>
            <span className={styles.payoffArrow}>↓</span>
          </div>
          <p className={styles.payoffBody}>
            Every set of transformations is packaged into a versioned Pond with declared dependencies. The DAG follows
            from those declarations, and major versions run side by side.
          </p>
        </a>

        <a className={styles.payoffCard} href="#demand">
          <div className={styles.payoffHeader}>
            <span className={styles.payoffTitle}>Pull Orchestration</span>
            <span className={styles.payoffArrow}>↓</span>
          </div>
          <p className={styles.payoffBody}>
            Schedules are set at the end of the pipeline, on the outputs and apps actually used. Nothing runs unless
            something downstream consumes it.
          </p>
        </a>

        <a className={styles.payoffCard} href="#incremental">
          <div className={styles.payoffHeader}>
            <span className={styles.payoffTitle}>Modern Incrementality</span>
            <span className={styles.payoffArrow}>↓</span>
          </div>
          <p className={styles.payoffBody}>
            Changes propagate across Ponds as DBSP Z-sets, so even bushy joins and aggregations skip computing anything
            that could not have changed since the last run.
          </p>
        </a>

        <a className={styles.payoffCard} href="#catalog">
          <div className={styles.payoffHeader}>
            <span className={styles.payoffTitle}>Data Lives With Code</span>
            <span className={styles.payoffArrow}>↓</span>
          </div>
          <p className={styles.payoffBody}>
            The orchestrator and catalog live together in the Catchment, with schemas, lineage, and schema contracts
            scoped to each major Pond version.
          </p>
        </a>

        <a className={`${styles.payoffCard} ${styles.payoffCardWide}`} href="#apps">
          <div className={styles.payoffHeader}>
            <span className={styles.payoffTitle}>Hosted Data Apps</span>
            <span className={styles.payoffArrow}>↓</span>
          </div>
          <p className={styles.payoffBody}>
            An App is another Pond at the end of the pipeline. Multiple data apps share the same versioned tables
            consistently, with built-in Records (Postgres) and Media storage, starting on demand or serving from the
            Edge.
          </p>
        </a>
      </div>

      <p className={styles.proseMuted}>
        <a href="#start">
          <strong>Python-based and CLI-first ↓</strong>
        </a>{' '}
        Ponds are plain Python or SQL, with every operation scriptable from the CLI.
      </p>
    </Section>
  );
}

function ModularTransformations(): ReactNode {
  return (
    <Section id="upgrade" eyebrow="Modular Transformations" title="Treat transformations like software packages.">
      <p className={styles.prose}>
        Ponds use strict SemVer conventions. A new major version runs <strong>concurrently</strong> with the old one
        and stays idle until something consumes from it. You avoid coordinating big-bang migrations across downstream
        consumers.
      </p>

      <DemoSlot src="/img/docs/upgrade-pin" aspectRatio="2000/672" poster="/img/docs/upgrade-pin.poster.webp" />

      <p className={styles.proseMuted}>
        Deploy breaking changes as a new major-version Pond and let each downstream Pond or App move across on its own
        schedule. See <Link to="/concepts/ponds#versioning">Versioning</Link>.
      </p>
    </Section>
  );
}

function PullOrchestration(): ReactNode {
  return (
    <Section id="demand" eyebrow="Pull Orchestration" title="Only run what's used.">
      <p className={styles.prose}>
        Push orchestration sets schedules at the <strong>start</strong> of a pipeline. It throttles work downstream of
        a slow step, but keeps running pipelines that nobody consumes. Setting schedules at the <strong>end</strong> of
        a pipeline paces work both upstream and downstream of a bottleneck, and ensures only consumed paths stay fresh.
      </p>

      <DemoSlot src="/img/docs/ripple" aspectRatio="2000/494" poster="/img/docs/ripple.poster.webp" />

      <p className={styles.proseMuted}>
        No run-time prediction is required. Each step reacts locally to downstream demand. See{' '}
        <Link to="/concepts/orchestration">Orchestration</Link>, or try it in the{' '}
        <Link href={PLAYGROUND}>Playground</Link>.
      </p>
    </Section>
  );
}

function ModernIncrementality(): ReactNode {
  return (
    <Section id="incremental" eyebrow="Modern Incrementality" title="Only compute what's changed.">
      <p className={styles.prose}>
        Incremental pipelines are usually hand-rolled and fragile. Duckstring's DBSP-based <em>Trickle</em> builder
        provides distributive and algebraic operators out of the box. Using weighted change rows (Z-sets) and
        changed-key detection, queries skip any work that could not have changed since the previous run.
      </p>

      <DemoSlot src="/img/docs/trickle" aspectRatio="16/9" poster="/img/docs/trickle.poster.png" />

      <p className={styles.proseMuted}>
        Change tracking is managed by Duckstring, so even large joins and aggregations stay fast and cheap. See{' '}
        <Link to="/concepts/trickles">Trickles</Link>.
      </p>
    </Section>
  );
}

function Catalog(): ReactNode {
  return (
    <Section id="catalog" eyebrow="Data Lives With Code" title="Manage code and assets together.">
      <p className={styles.prose}>
        The execution environment is the Catchment, which is also the catalog. Each major Pond version owns its schema,
        with tables, lineage, run history, and schema contracts tracked alongside the code that produces them.
      </p>

      <DemoSlot src="/img/docs/catalog" aspectRatio="16/9" poster="/img/docs/catalog.poster.webp" />

      <p className={styles.proseMuted}>
        Query published tables from the CLI, Python, or any Postgres client. See{' '}
        <Link to="/concepts/catchments#data">Catalog</Link>.
      </p>
    </Section>
  );
}

function DataApps(): ReactNode {
  return (
    <Section id="apps" eyebrow="Hosted Data Apps" title="Ship data apps right beside the data.">
      <p className={styles.prose}>
        An App is a Pond that serves a web frontend or service instead of running batch steps. Because it declares its
        Sources like any other Pond, multiple data apps can combine and reuse the same versioned tables consistently,
        protected by schema contracts and kept fresh by pull orchestration.
      </p>
      <p className={styles.prose}>
        Apps wake on demand and sleep when idle, or serve externally from the Edge while the Catchment stays asleep.
        Built-in <Link to="/guides/records_and_media">Records and Media</Link> let apps capture user input and files
        that upstream or downstream Ponds can read directly.
      </p>

      <DemoSlot src="/img/docs/apps" aspectRatio="16/9" poster="/img/docs/apps.poster.webp" />

      <p className={styles.proseMuted}>
        See <Link to="/guides/building_apps">Building Apps</Link> and{' '}
        <Link to="/guides/serving_apps_from_an_edge">Serving Apps from an Edge</Link>.
      </p>
    </Section>
  );
}

function GetStarted(): ReactNode {
  return (
    <Section id="start" eyebrow="Flexible by Design" title="Everything is a Pond.">
      <p className={styles.prose}>
        Bring existing transformations straight in as Ponds: plain SQL, Python, dbt projects, or Ibis. You can also
        call an external service and use Duckstring for scheduling and lineage alone.
      </p>

      <DemoSlot src="/img/docs/cli" aspectRatio="16/9" poster="/img/docs/cli.poster.png" />

      <p className={styles.prose}>
        Every action against a Catchment is CLI-first, scriptable in CI, and ready for coding agents to build and
        deploy against directly.
      </p>
    </Section>
  );
}

const ROUTES: {title: string; body: string; to?: string; href?: string}[] = [
  {
    title: 'Quickstart',
    body: 'Start a local Catchment, deploy the demo pipeline, and query results in five minutes.',
    to: '/quickstart',
  },
  {
    title: 'Interactive Playground',
    body: 'Explore pull orchestration and incremental Trickles in your browser with nothing to install.',
    href: PLAYGROUND,
  },
  {
    title: 'Concepts & Guides',
    body: 'Dive into Ponds, Ripples, Catchments, Trickles, and building data apps.',
    to: '/concepts/ponds',
  },
  {
    title: 'GitHub',
    body: 'Inspect the source, follow releases, or open a discussion.',
    href: 'https://github.com/duckstring-dev/duckstring',
  },
];

function Routes(): ReactNode {
  return (
    <Section>
      <div className={styles.routes}>
        {ROUTES.map((r) => (
          <Link key={r.title} className={styles.routeCard} to={r.to} href={r.href}>
            <span className={styles.routeTitle}>
              {r.title} <span className={styles.routeArrow}>→</span>
            </span>
            <span className={styles.routeBody}>{r.body}</span>
          </Link>
        ))}
      </div>
    </Section>
  );
}

function Hosting(): ReactNode {
  return (
    <>
      <section className={styles.hosting}>
        <p>Interested in hosted Catchments or enterprise support?</p>
        <a href="mailto:contact@duckstring.com">contact@duckstring.com →</a>
      </section>
      <p className={styles.signoff}>Get your ducks in a row.</p>
    </>
  );
}

export default function Landing(): ReactNode {
  return (
    <div className={styles.canvas}>
      <div className={styles.heroGlow} aria-hidden />
      <Hero />
      <Story />
      <WhatIsThis />
      <ModularTransformations />
      <PullOrchestration />
      <ModernIncrementality />
      <Catalog />
      <DataApps />
      <GetStarted />
      <Routes />
      <Hosting />
    </div>
  );
}
