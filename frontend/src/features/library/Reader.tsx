/*
 * SPDX-FileCopyrightText: 2026 lyty1997
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */

import {
  Component, createContext, useContext, useEffect, useLayoutEffect, useState, type ReactNode, type RefObject,
} from "react";
import Markdown, { type ExtraProps, type Options } from "react-markdown";

import type { Material, Preview } from "../../api/library";
import { readIllustration, type Target } from "../../api/revisions";
import { useTranslation } from "../../i18n";
import { PREVIEW_REHYPE_PLUGINS, PREVIEW_REMARK_PLUGINS } from "../task/markdownSanitize";
import { registerOffsets, selectionRanges, type EvidenceBlock, type Hit } from "./evidence";
import {
  readingHandlers, readingSource, readingSyntax, readingVisibility, type PreviewMarkup, type ReadingBlock,
} from "./readingSyntax";
import { useReadingError } from "./useReadingError";

type Context = Target | Pick<Preview, "stage_id">;
interface Illustrations {
  readonly images: ReturnType<typeof readingSource>["images"];
  readonly context: Context;
}
const Materials = createContext<Illustrations | undefined>(undefined);
const forbidden = ["source", "video", "audio", "picture", "iframe", "object", "embed", "link", "style", "script"];

function Illustration({ asset, context, alt }: {
  readonly asset: Material;
  readonly context: Context;
  readonly alt: string;
}): React.JSX.Element {
  const { t } = useTranslation();
  const report = useReadingError();
  const [url, setUrl] = useState<string>();
  const [failure, setFailure] = useState<string>();
  useEffect(() => {
    const controller = new AbortController();
    let current: string | undefined;
    void readIllustration(context, asset, controller.signal).then((blob) => {
      if (controller.signal.aborted) return;
      current = URL.createObjectURL(blob);
      setUrl(current);
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setFailure(report(error));
    });
    return () => {
      controller.abort();
      if (current) URL.revokeObjectURL(current);
    };
  }, [asset, context, report]);
  if (failure) return <span className="lib-placeholder">{alt} · {t("library.error", { reason: failure })}</span>;
  return url ? <img src={url} alt={alt} onError={() => { setFailure("IMAGE_DECODE"); }} />
    : <span className="lib-placeholder">{alt} · {t("common.loading")}</span>;
}

/** 只接受完整单元确认的可见位置。原生 HTML 的 src 和 alt 都不能替代附件授权或图注。 */
function Figure({ node }: ExtraProps): React.JSX.Element | undefined {
  const materials = useContext(Materials);
  const { t } = useTranslation();
  const at = node?.position?.start.offset;
  const image = at === undefined ? undefined : materials?.images.get(at);
  if (!materials || !image || image.end !== node?.position?.end.offset) return;
  const { asset, alt } = image;
  if (!asset) return <span className="lib-placeholder">{alt} · {t("library.noImage")}</span>;
  return <Illustration key={asset.ref.id} asset={asset} context={materials.context} alt={alt} />;
}

/** 坏格式只影响对应块，原文仍能核对。 */
class Guard extends Component<{ readonly children: ReactNode; readonly fallback: ReactNode }> {
  override state = { failed: false };
  static getDerivedStateFromError(): { failed: true } { return { failed: true }; }
  override render(): ReactNode { return this.state.failed ? this.props.fallback : this.props.children; }
}

interface ReaderProps {
  readonly block?: ReadingBlock | undefined;
  readonly preview?: PreviewMarkup;
  readonly text: string;
  readonly context: Context;
  readonly assets: readonly Material[];
  readonly plain: boolean;
  readonly evidence: string;
}

function Formatted({ text, context, block, preview, assets }: ReaderProps): React.JSX.Element | undefined {
  // Markdown 中的普通引用定义只有原文入口。分块后失去容器，不能重新判为缩进代码。
  if (block?.kind === "text") return;
  const projection = readingSource(text, block, preview, assets);
  const remark: NonNullable<Options["remarkPlugins"]> = [
    ...PREVIEW_REMARK_PLUGINS, [readingSyntax, projection, block?.kind ?? ""],
  ];
  const rehype: NonNullable<Options["rehypePlugins"]> = [
    [readingVisibility, projection], ...PREVIEW_REHYPE_PLUGINS, [registerOffsets, projection.origin],
  ];
  return <Materials.Provider value={{ context, images: projection.images }}>
    <Markdown remarkPlugins={remark} remarkRehypeOptions={readingHandlers} rehypePlugins={rehype}
      disallowedElements={forbidden} components={{ img: Figure }}>{text}</Markdown>
  </Materials.Provider>;
}

export function Reader(props: ReaderProps): React.JSX.Element {
  const { text, plain, context, evidence } = props;
  const { t } = useTranslation();
  const original = <pre className={"stage_id" in context && plain ? "lib-text" : "lib-original"}>
    <span data-from={0} data-to={text.length}>{text}</span>
  </pre>;
  return (
    <div className="lib-render" data-evidence={evidence}>
      {plain ? original : <Guard fallback={<p className="lib-warning">{t("library.renderFailed")}</p>}>
        <Formatted {...props} />
      </Guard>}
    </div>
  );
}

export function SelectionPanel({ root, blocks }: {
  readonly root: RefObject<HTMLElement | null>;
  readonly blocks: EvidenceBlock[];
}): React.JSX.Element | undefined {
  const { t } = useTranslation();
  const [hits, setHits] = useState<Hit[]>([]);
  // 新正文刚挂载就可能产生选区。提交时同步替换订阅，在事件到达时才读取原文。
  useLayoutEffect(() => {
    const update = (): void => {
      const selection = document.getSelection();
      if (root.current && selection?.rangeCount === 1 && !selection.isCollapsed) {
        setHits(selectionRanges(root.current, selection.getRangeAt(0), blocks));
      }
    };
    document.addEventListener("selectionchange", update);
    return () => { document.removeEventListener("selectionchange", update); };
  }, [blocks, root]);
  if (hits.length === 0) return;
  return <aside className="lib-selection" role="status">
    <div className="lib-row"><strong>{t("library.selection")}</strong>
      <button type="button" onClick={() => { setHits([]); }}>{t("common.close")}</button></div>
    {hits.map((hit) => <div key={hit.id + "-" + String(hit.start)}>
      <small>{hit.unit} · {hit.id} · UTF-8 [{hit.start}, {hit.end})</small>
      {hit.approximate && <p className="lib-warning">{t("library.wholeBlock")}</p>}
      <pre>{hit.quote}</pre>
    </div>)}
  </aside>;
}
