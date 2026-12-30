/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */

import { useEffect, useRef, useState } from "react";

import { canKeepPage } from "../../api/library";
import {
  downloadMaterial, readPage, sourceInfo, type ReadingPage, type Removal, type SourceDetails, type Target,
} from "../../api/revisions";
import { useTranslation } from "../../i18n";
import { issues } from "./issues";
import { LibraryBackup, type BackupState } from "./LibraryBackup";
import { PendingRemovals, SourceActions } from "./SourceActions";
import { useEntries } from "./useEntries";
import { useReadingError } from "./useReadingError";
import { Reader, SelectionPanel } from "./Reader";
import { readingPath, restoreBlock, type ReadingTarget } from "./readingRoute";

export type ArchiveSelection = ReadingTarget | "first" | "list";

interface BrowseProps {
  readonly libraryId: string;
  readonly target: ArchiveSelection;
  readonly removing: readonly string[];
  readonly navigate: (next: ReadingTarget) => void;
  readonly changed: (result: Removal) => void;
}

interface Props extends BrowseProps {
  readonly version: number;
  readonly backup: BackupState;
  readonly updateBackup: (state: BackupState) => void;
  readonly remove: (target: Target) => void;
  readonly onAction: () => void;
}

type Actions = (info: SourceDetails) => React.ReactNode;

function Locations({ block }: {
  readonly block: ReadingPage["blocks"][number];
}): React.JSX.Element {
  const { t } = useTranslation();
  const { first_line: start, last_line: end } = block.span;
  const cells = new Map(block.table?.cells.map((cell) => [cell.number, cell]));
  return (
    <details>
      <summary>
        {start === end ? t("library.line", { n: start }) : t("library.positions", { start, end })}
        {" · "}{t("library.anchors")} {block.anchors.length}
      </summary>
      <p>{t("library.blockBytes", { id: block.block_id })}</p>
      {block.anchors.map((a) => {
        const cell = a.detail.number === undefined ? undefined : cells.get(a.detail.number);
        const label = [
          t("library.anchor." + a.kind), a.detail.page, a.detail.name, a.detail.bbox?.join(", "),
          cell && t("library.cellLocation", { row: cell.row, column: cell.column, n: cell.number }),
          cell && cell.headers.length > 0 && t("library.cellHeaders", { ids: cell.headers.join(", ") }),
          cell && cell.row_keys.length > 0 && t("library.rowKeys", { ids: cell.row_keys.join(", ") }),
        ].filter(Boolean).join(" · ");
        return <p key={a.anchor_id}>{label} · [{a.span.start}, {a.span.end})</p>;
      })}
    </details>
  );
}

function BlockLink({ library, page, block, navigate }: {
  readonly library: string;
  readonly page: ReadingPage;
  readonly block: string;
  readonly navigate: Props["navigate"];
}): React.JSX.Element {
  const { t } = useTranslation();
  const [status, setStatus] = useState<"copied" | "manual">();
  const target = { source_id: page.source_id, revision_id: page.revision_id, block };
  const path = readingPath(library, target);
  if (!path) return <span>{t("library.error", { reason: "INVALID_REVISION" })}</span>;
  const address = new URL(path, location.origin).href;
  async function copy(): Promise<void> {
    try {
      await navigator.clipboard.writeText(address);
      setStatus("copied");
    } catch {
      setStatus("manual");
    }
  }
  return <>
    <a href={path} onClick={(event) => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      navigate(target);
    }}>{t("library.goBlock")}</a>
    <button type="button" onClick={() => { void copy(); }}>
      {t(status === "copied" ? "library.copiedBlock" : "library.copyBlock")}
    </button>
    {status === "manual" && <input aria-label={t("library.copyBlock")} readOnly value={address}
      onFocus={(event) => { event.target.select(); }} />}
  </>;
}

function UnitReading({ page, unit, library, navigate }: {
  readonly page: ReadingPage;
  readonly unit: ReadingPage["units"][number];
  readonly library: string;
  readonly navigate: Props["navigate"];
}): React.JSX.Element {
  const { t } = useTranslation();
  const report = useReadingError();
  const [error, setError] = useState<string>();
  const blocks = page.blocks.filter((b) => b.unit_id === unit.unit_id);
  return (
    <section className="lib-stack lib-unit">
      <div className="lib-row">
        <strong>{unit.name}</strong>
        <small>{t("library." + (unit.evidence.precision ?? "text"))}</small>
      </div>
      <div className="lib-blocks">
        {blocks.map((block) => (
          <section className="lib-block" tabIndex={-1} key={block.block_id} id={"block-" + block.block_id}>
            <Reader context={page} text={block.text} evidence={block.block_id}
              block={block}
              assets={unit.assets.filter((a) => block.anchors.some((anchor) =>
                anchor.kind === "attachment" && anchor.detail.name === a.name))}
              plain={["txt", "code"].includes(page.metadata.format)} />
            {block.reason && <p className="lib-warning">{t("library." + block.reason)}</p>}
            <div className="lib-tools">
              <Locations block={block} />
              <BlockLink library={library} page={page} block={block.block_id} navigate={navigate} />
            </div>
            {!["txt", "code"].includes(page.metadata.format) &&
              <details><summary>{t("library.raw")}</summary><pre className="lib-original">{block.text}</pre></details>}
          </section>
        ))}
      </div>
      {unit.assets.map((asset) => (
        <div className="lib-row lib-asset" key={asset.ref.id}>
          <span>{t("library." + asset.ref.role)} · {asset.name}</span>
          <small>{asset.ref.size.toLocaleString()} B</small>
          <button type="button" onClick={() => {
            setError(undefined);
            void downloadMaterial(page, asset).catch((error_: unknown) => { setError(report(error_)); });
          }}>{t("library.download")}</button>
        </div>
      ))}
      {error && <p role="alert">{t("library.error", { reason: error })}</p>}
    </section>
  );
}

function Revision({ target, navigate, actions, library }: {
  readonly target: ReadingTarget;
  readonly library: string;
  readonly actions: Actions;
  readonly navigate: Props["navigate"];
}): React.JSX.Element {
  const { t, language } = useTranslation();
  const report = useReadingError();
  const [info, setInfo] = useState<SourceDetails>();
  const [reading, setReading] = useState<ReadingPage>();
  const [error, setError] = useState<string>();
  const [working, setWorking] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const source = target.source_id;
  const revision = target.revision_id;
  const article = useRef<HTMLElement>(null);
  useEffect(() => {
    let closed = false;
    const controller = new AbortController();
    // 两个请求都可能先得知停读，另一个请求先断网也不能吞掉拒读结果。
    function failed(error_: unknown): undefined {
      if (!closed) setError(report(error_));
    }
    void Promise.all([
      sourceInfo(source, controller.signal).catch(failed),
      readPage({ source_id: source, revision_id: revision }, undefined,
        target.block ?? "first", controller.signal).catch(failed),
    ]).then(([details, page]) => {
      if (closed || !details || !page) return;
      if (page.current !== (details.current_revision_id === revision)) {
        setError("REVISION_CHANGED");
        return;
      }
      setInfo(details);
      setReading(page);
    });
    return () => { closed = true; controller.abort(); };
  }, [source, revision, attempt, report, target.block]);
  useEffect(() => {
    if (!reading) return;
    const frame = requestAnimationFrame(() => { restoreBlock(target.block); });
    return () => { cancelAnimationFrame(frame); };
  }, [reading, target.block]);
  async function more(): Promise<void> {
    if (!reading?.next_cursor || working) return;
    setWorking(true);
    setError(undefined);
    try {
      const page = await readPage(target, reading.next_cursor);
      if (page.current !== reading.current) {
        setReading(undefined);
        setError("REVISION_CHANGED");
        return;
      }
      const seen = new Set(reading.units.map((unit) => unit.unit_id));
      setReading({
        ...page, blocks: [...reading.blocks, ...page.blocks],
        units: [...reading.units, ...page.units.filter((unit) => !seen.has(unit.unit_id))],
      });
    } catch (error_: unknown) {
      if (!canKeepPage(error_)) setReading(undefined);
      setError(report(error_));
    } finally {
      setWorking(false);
    }
  }
  if (error && !reading) return <div className="lib-stack">
    <p role="alert">{t("library.error", { reason: error })}</p>
    <button type="button" onClick={() => {
      setError(undefined);
      setInfo(undefined);
      setAttempt((last) => last + 1);
    }}>{t("common.retry")}</button>
  </div>;
  if (!info || !reading) return <p role="status">{t("common.loading")}</p>;
  const notes = issues({ units: reading.units, quality: reading.metadata.quality }, t);
  const { decision } = reading.metadata;
  const move = (block: string): void => { navigate({ source_id: source, revision_id: revision, block }); };
  const previous = reading.previous_block_id;
  const next = reading.next_block_id;
  return (
    <article className="lib-card lib-detail lib-stack lib-revision" ref={article}>
      <header>
        <small>{reading.metadata.format.toUpperCase()} · {t(reading.current ?
          "library.current" : "library.historical")}</small>
        <h2>{reading.metadata.name}</h2>
        <div className="lib-meta">
          <span>{t(decision.policy.local_only ? "library.localOnly" : "library.local")}</span>
          <span>{t("library." + decision.check)}</span>
          {decision.private_task && <span>{t("library.privateTask")}</span>}
          {reading.current && info.jobs.map((job) => (
            <span key={job.kind}>{t("library." + job.kind)} · {t("library.job." + job.state)}</span>
          ))}
        </div>
        {reading.current && info.jobs.length > 0 && <p className="lib-note">{t("library.jobsNotice")}</p>}
      </header>
      <label>
        {t("library.revision")}
        <select value={revision} onChange={(event) => {
          navigate({ source_id: source, revision_id: event.target.value });
        }}>
          {info.revisions.map((row) => (
            <option key={row.revision_id} value={row.revision_id}>
              {t(row.revision_id === info.current_revision_id ? "library.current" : "library.historical")}
              {" · "}{new Date(row.created_at).toLocaleString(language)} · {row.revision_id}
            </option>
          ))}
        </select>
      </label>
      {notes.length > 0 && <details open className="lib-warning">
        <summary>{t("library.warnings")} · {notes.length}</summary>
        <ul>{notes.map((note) => <li key={note}>{note}</li>)}</ul>
      </details>}
      <div className="lib-controls">
        {previous && <button className="lib-prev" type="button"
          onClick={() => { move(previous); }}>{t("library.prev")}</button>}
        {reading.chapters && reading.chapters.length > 0 && <details>
          <summary>{t("library.outline")}</summary>
          <nav aria-label={t("library.outline")}>
            {reading.chapters.map((entry) => <button key={entry.block_id} type="button"
              style={{ paddingInlineStart: String(entry.level) + "em" }}
              onClick={() => { move(entry.block_id); }}>{entry.title}</button>)}
          </nav>
        </details>}
        {target.block && <button type="button" onClick={() => { history.back(); }}>{t("library.back")}</button>}
        {next && <button className="lib-next" type="button"
          onClick={() => { move(next); }}>{t("library.next")}</button>}
      </div>
      <SelectionPanel root={article} blocks={reading.blocks.map((block) => ({
        id: block.block_id, unit: block.unit_id, text: block.text, start: block.span.start, end: block.span.end,
        hidden: block.hidden_ranges, images: block.image_nodes,
      }))} />
      {reading.units.map((unit) => <UnitReading key={unit.unit_id} unit={unit} page={reading}
        library={library} navigate={navigate} />)}
      {error && <p role="alert">{t("library.error", { reason: error })}</p>}
      {reading.next_cursor && <button type="button" disabled={working}
        onClick={() => { void more(); }}>{t("library.more")}</button>}
      {reading.current && actions(info)}
    </article>
  );
}

function Catalogue({ libraryId, target, navigate, changed, actions, removing, backup }: BrowseProps & {
  readonly actions: Actions;
  readonly backup: React.ReactNode;
}): React.JSX.Element {
  const { t, language } = useTranslation();
  const { page, error, loading, more, retry } = useEntries(libraryId);
  const rows = page?.items.filter((row) => !removing.includes(row.source_id));
  const first = rows?.[0];
  const active = target === "first"
    ? first && { source_id: first.source_id, revision_id: first.current_revision_id }
    : (target === "list" ? undefined : target);
  return (
    <>
    <PendingRemovals libraryId={libraryId} changed={changed} />
    <div className="lib-columns lib-archive">
      <div className="lib-stack lib-list">
        {error && <p role="alert">{t("library.error", { reason: error })}</p>}
        {error && !page && <button type="button" onClick={retry}>{t("common.retry")}</button>}
        {loading && <p role="status">{t("common.loading")}</p>}
        {rows?.length === 0 && <p className="lib-note">{t("library.empty")}</p>}
        {page && rows?.map((row) => (
          <button type="button" key={row.source_id} className="lib-item"
            aria-pressed={active?.source_id === row.source_id}
            onClick={() => { navigate({ source_id: row.source_id, revision_id: row.current_revision_id }); }}>
            <span>{row.name}</span>
            <small>{new Date(row.created_at).toLocaleString(language)} · {row.current_revision_id.slice(0, 10)}</small>
            <small>{row.collections.length === 0 ? t("library.unfiled") :
              page.collections.filter((c) => row.collections.includes(c.id)).map((c) => c.name).join(" · ")}</small>
          </button>
        ))}
        {page?.next_cursor && <button type="button" disabled={loading} onClick={more}>{t("library.more")}</button>}
        {page && backup}
      </div>
      {page && active && !removing.includes(active.source_id) &&
        <Revision key={active.revision_id + ("block" in active ? active.block ?? "" : "")}
          target={active} navigate={navigate} actions={actions} library={libraryId} />}
      {target === "list" && rows && rows.length > 0 && <p className="lib-note">{t("library.noSelection")}</p>}
    </div>
    </>
  );
}

/** 清理使两种游标失效。只保留当前面板里尚未确认的选择，清单和正文重新读取。 */
export function Archive({ version, backup, updateBackup, remove, onAction, ...view }: Props): React.JSX.Element {
  const [deleting, setDeleting] = useState<Target>();
  const [confirm, setConfirm] = useState(false);
  function select(target: ReadingTarget): void {
    setDeleting(undefined);
    view.navigate(target);
  }
  function actions(info: SourceDetails): React.ReactNode {
    const ask = deleting?.source_id === info.source_id && deleting.revision_id === info.current_revision_id;
    return <SourceActions info={info} remove={remove} ask={ask} setAsk={(open) => {
      onAction();
      setDeleting(open ? { source_id: info.source_id, revision_id: info.current_revision_id } : undefined);
    }} />;
  }
  // 确认期间首项可能被挤到下一页。关闭提示后恢复原有选择方式。
  const target = view.target === "first" && deleting ? deleting : view.target;
  return <Catalogue key={version} {...view} target={target} navigate={select} actions={actions}
    backup={<LibraryBackup libraryId={view.libraryId} state={backup} changed={updateBackup}
      confirm={confirm} setConfirm={(open) => { onAction(); setConfirm(open); }} />} />;
}
