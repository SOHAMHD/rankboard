import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useEditor, EditorContent } from "@tiptap/react";
import StarterKit from "@tiptap/starter-kit";
import { TabIndent } from "../lib/tabIndent";
import {
  ChevronUp,
  ChevronDown,
  Trash2,
  Plus,
  Save,
  LoaderCircle,
  AlertTriangle,
  Lock,
  Type,
  LayoutGrid,
} from "lucide-react";
import { api } from "../api";
import { useToast } from "../toast.jsx";
import { ErrorNote, BTN_PRIMARY, BTN_GHOST, monthLabel } from "../ui";
import { createBlobNode } from "../lib/blobNode";
import { processLogoFile } from "../lib/logoImage";
import DownloadReportButton from "../lib/DownloadReportButton";
import {
  makeSuggestion,
  SuggestionMenu,
  BlobPalette,
  buildPaletteItems,
  blobInsertNodes,
  Toolbar,
} from "./ReportEditor";
import ReportDocument, {
  HeaderBlock,
  MetricGridBlock,
  DataTableBlock,
  ChartBlock,
  BacklinksBlock,
} from "./ReportDocument";

function newId(prefix) {
  return `${prefix}-${Date.now()}-${Math.floor(Math.random() * 1e6)}`;
}

function newFreeTextBlock() {
  return {
    id: newId("freetext"),
    type: "narrative",
    role: "free_text",
    title: "",
    paragraphs: [],
    bullets: [],
    editable: true,
    doc: { type: "doc", content: [{ type: "paragraph" }] },
  };
}

// A standalone section heading: it carries only a title, starts a new page in the
// report, and the team adds text blocks beneath it.
function newHeadingBlock() {
  return {
    id: newId("heading"),
    type: "section_heading",
    role: "section_heading",
    title: "New Section",
    editable: true,
  };
}

function docFromNarrative(block) {
  if (block.doc && block.doc.type === "doc") return block.doc;
  const content = [];
  for (const p of block.paragraphs || []) {
    content.push({ type: "paragraph", content: p ? [{ type: "text", text: p }] : [] });
  }
  const bullets = block.bullets || [];
  if (bullets.length) {
    content.push({
      type: "bulletList",
      content: bullets.map((b) => ({
        type: "listItem",
        content: [{ type: "paragraph", content: b ? [{ type: "text", text: b }] : [] }],
      })),
    });
  }
  if (!content.length) content.push({ type: "paragraph" });
  return { type: "doc", content };
}

const EDITABLE_TABLE_ID = "keywords";
const ACHIEVEMENTS_BLOCK_ID = "achievements";

function sameList(a, b) {
  return a.length === b.length && a.every((v, i) => v === b[i]);
}

/**
 * Has the user typed in this narrative block?
 *
 * The comparison has to be against the WHOLE doc, not just the bullet text. The
 * editor stores hand edits only in `doc` — `bullets` and `paragraphs` are never
 * written back — so a check that looked at bullet strings alone treated a
 * reworded-with-bold bullet, an added paragraph, or an inserted data chip as
 * "untouched" and threw the doc away on the next row toggle.
 */
function narrativeIsUntouched(block) {
  if (!block.doc) return true;
  const pristine = docFromNarrative({ ...block, doc: undefined });
  return JSON.stringify(block.doc) === JSON.stringify(pristine);
}

/**
 * Keep the Achievements bullets in step with the Keyword Rankings table.
 *
 * The bullets are written from the biggest rank improvements when the report is
 * generated, and the table's `included` flags come later — so excluding a
 * keyword from the table used to leave it named in Achievements anyway, in a
 * report that had deliberately left it out.
 *
 * `autoBullets` / `autoBulletTerms` hold the pristine generated list, so this
 * filters rather than re-generates: re-including a keyword brings its exact line
 * back. Skipped entirely once the user has edited the block by hand — their
 * wording always wins.
 */
function syncAchievements(blocks) {
  const table = blocks.find((b) => b.id === EDITABLE_TABLE_ID);
  const ach = blocks.find((b) => b.id === ACHIEVEMENTS_BLOCK_ID);
  if (!table || !ach) return blocks;

  const autoBullets = ach.autoBullets;
  const autoTerms = ach.autoBulletTerms;
  if (!Array.isArray(autoBullets) || !Array.isArray(autoTerms) || !autoBullets.length) {
    return blocks;
  }

  // Any hand edit at all — reworded bullet, added paragraph, applied bold,
  // inserted data chip — stops the sync. The user's wording always wins.
  if (!narrativeIsUntouched(ach)) return blocks;

  const excluded = new Set(
    (table.rows || [])
      .filter((r) => r.included === false)
      .map((r) => (r.cells || {}).term)
  );
  const bullets = autoBullets.filter((_, i) => !excluded.has(autoTerms[i]));
  if (sameList(bullets, ach.bullets || [])) return blocks;

  const paragraphs = bullets.length
    ? []
    : ach.paragraphs && ach.paragraphs.length
      ? ach.paragraphs
      : ["Key wins for this period will be summarised here."];

  const next = {
    ...ach,
    bullets,
    paragraphs,
    docVersion: (ach.docVersion || 0) + 1,
  };
  // Drop the cached doc so docFromNarrative rebuilds it from the new bullets.
  delete next.doc;
  return blocks.map((b) => (b.id === ACHIEVEMENTS_BLOCK_ID ? next : b));
}

const DATA_BLOCK_TYPES = new Set([
  "report_header",
  "metric_grid",
  "data_table",
  "chart",
  "backlinks_list",
]);

function ReadOnlyDataBlock({ block, hideTitle }) {
  switch (block.type) {
    case "report_header":
      return <HeaderBlock block={block} />;
    case "metric_grid":
      return <MetricGridBlock block={block} hideTitle={hideTitle} />;
    case "data_table":
      return <DataTableBlock block={block} hideTitle={hideTitle} />;
    case "chart":
      return <ChartBlock block={block} hideTitle={hideTitle} />;
    case "backlinks_list":
      return <BacklinksBlock block={block} hideTitle={hideTitle} />;
    default:
      return null;
  }
}

export default function ReportDocumentEditor({ version, blobs, canSend = false, canEditLocked = false }) {
  const isDraft = version.status === "draft";
  // An Admin correcting a mistake gets the editor even once the report has left
  // draft. The server enforces the same rule, so this only decides which of the
  // two views is mounted.
  if (!isDraft && !canEditLocked) {
    return (
      <div className="w-full">
        <p className="mb-3 text-sm text-stone-600 bg-stone-50 border border-stone-200 rounded-lg px-3 py-2 flex items-center gap-2">
          <Lock size={14} /> This report is <b>{version.status}</b> and can't be edited. You're viewing it read-only.
        </p>
        <ReportDocument version={version} blobs={blobs} />
      </div>
    );
  }
  return (
    <EditableDoc
      version={version}
      blobs={blobs}
      canSend={canSend}
      unlockedNotice={!isDraft ? version.status : null}
    />
  );
}

function NarrativeEditor({ block, BlobNode, suggestion, onDocChange, onFocusEditor }) {
  const initialDoc = useMemo(() => docFromNarrative(block), [block.id]);

  const editor = useEditor(
    {
      editable: true,
      immediatelyRender: false,
      extensions: [StarterKit, TabIndent, BlobNode.configure({ suggestion })],
      content: initialDoc,
      editorProps: {
        attributes: { class: "report-prose focus:outline-none min-h-[64px] px-3 py-2" },
      },
      onUpdate: ({ editor }) => onDocChange(block.id, editor.getJSON()),
      onFocus: ({ editor }) => onFocusEditor(editor),
    },
    []
  );

  useEffect(() => {
    onDocChange(block.id, initialDoc);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <div>
      <Toolbar editor={editor} />
      <div className="bg-white border border-stone-200 rounded-lg overflow-hidden">
        <EditorContent editor={editor} />
      </div>
    </div>
  );
}

function TargetsGridEditor({ block, onSetValue }) {
  const columns = block.columns || [];
  const fields = block.fields || [];
  const values = block.values || {};
  return (
    <div>
      {columns.map((col) => (
        <div key={col.key} className="mb-4">
          <h4 className="text-sm font-semibold text-blue-700 mb-2">{col.label}</h4>
          <div className="grid grid-cols-2 sm:grid-cols-3 gap-3">
            {fields.map((f) => (
              <label key={f.key} className="block">
                <span className="text-xs text-stone-500">{f.label}</span>
                <input
                  type="text"
                  inputMode="numeric"
                  value={(values[col.key] || {})[f.key] ?? ""}
                  onChange={(e) => onSetValue(block.id, col.key, f.key, e.target.value)}
                  placeholder="\u2014"
                  className="mt-0.5 w-full rounded-md border border-stone-200 px-2 py-1 text-sm font-data focus:border-blue-400 focus:outline-none"
                />
              </label>
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}

// The "Wix Data" page. The section heading is the block title (edited through the
// shared title input above, like every block), and both the column headers and the
// cells are free text typed by a team member. Rows are capped at block.maxRows.
function EditableTableBlock({
  block,
  onColumnLabel,
  onCellChange,
  onAddRow,
  onRemoveRow,
}) {
  const columns = block.columns || [];
  const rows = block.rows || [];
  const maxRows = block.maxRows || 10;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm border-collapse">
        <thead>
          <tr>
            {columns.map((c) => (
              <th key={c.key} className="py-1.5 px-2 text-left align-bottom">
                <input
                  type="text"
                  value={c.label || ""}
                  onChange={(e) => onColumnLabel(block.id, c.key, e.target.value)}
                  placeholder="Column heading"
                  className="w-full rounded-md border border-stone-200 bg-stone-50 px-2 py-1 text-xs font-semibold text-stone-700 focus:border-orange-400 focus:outline-none"
                />
              </th>
            ))}
            <th className="w-8" aria-label="Remove row" />
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i} className="align-top">
              {columns.map((c) => (
                <td key={c.key} className="py-1 px-2">
                  <input
                    type="text"
                    value={(r.cells || {})[c.key] ?? ""}
                    onChange={(e) => onCellChange(block.id, i, c.key, e.target.value)}
                    className="w-full rounded-md border border-stone-200 px-2 py-1 text-sm focus:border-orange-400 focus:outline-none"
                  />
                </td>
              ))}
              <td className="py-1 px-1 text-center">
                <IconBtn label="Remove row" onClick={() => onRemoveRow(block.id, i)} danger>
                  <Trash2 size={14} />
                </IconBtn>
              </td>
            </tr>
          ))}
          {rows.length === 0 && (
            <tr>
              <td colSpan={(columns.length || 1) + 1} className="py-3 px-2 text-center text-xs text-stone-400">
                No rows yet — add one and fill it in.
              </td>
            </tr>
          )}
        </tbody>
      </table>
      <div className="mt-2 flex items-center gap-2">
        <button
          type="button"
          onClick={() => onAddRow(block.id)}
          disabled={rows.length >= maxRows}
          className={`${BTN_GHOST} px-3 py-1.5`}
        >
          <Plus size={14} /> Add row
        </button>
        <span className="text-xs text-stone-400">
          {rows.length} / {maxRows} rows
        </span>
      </div>
      <p className="mt-1 text-xs text-stone-400">
        Empty rows are left out of the generated report. Rename the section (heading
        above) and the column headings as needed — your changes appear in the PDF.
      </p>
    </div>
  );
}

function HeaderEditor({ block, onSetLogo }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const onFile = (e) => {
    const f = e.target.files && e.target.files[0];
    e.target.value = "";
    if (!f) return;
    // The trim is CPU-bound even after downscaling, so say something while it
    // runs — silence read as a broken upload.
    setBusy(true);
    processLogoFile(f).then((res) => {
      setBusy(false);
      if (!res.ok) {
        toast.error(res.message, { title: res.title });
        return;
      }
      onSetLogo(block.id, res.dataUrl);
    });
  };
  return (
    <div>
      <HeaderBlock block={block} />
      <div className="mt-2 flex items-center gap-3">
        <span className="text-xs font-semibold text-stone-500">Client logo (cover, left):</span>
        {block.clientLogo ? (
          <img src={block.clientLogo} alt="Client logo"
               className="h-10 rounded border border-stone-200 bg-white p-1 object-contain" />
        ) : (
          <span className="text-xs text-stone-500">none</span>
        )}
        <label className={`text-xs px-2 py-1 rounded-md border border-stone-200 inline-flex items-center gap-1.5 ${
          busy ? "text-stone-400 cursor-wait" : "text-stone-600 hover:bg-orange-50 hover:text-orange-700 cursor-pointer"
        }`}>
          {busy && <LoaderCircle size={12} className="animate-spin" />}
          {busy ? "Processing…" : block.clientLogo ? "Replace" : "Upload logo"}
          <input type="file" accept="image/*" onChange={onFile} disabled={busy} className="hidden" />
        </label>
        {block.clientLogo ? (
          <button type="button" onClick={() => onSetLogo(block.id, null)}
                  className="text-xs text-stone-400 hover:text-red-600">Remove</button>
        ) : null}
      </div>
    </div>
  );
}

function BlockFrame({ index, total, label, onUp, onDown, onDelete, onAddTextBelow, children }) {
  return (
    <div className="group relative rounded-xl border border-stone-200 bg-stone-50/40 p-2">
      <div className="flex items-center justify-between mb-1.5 px-1">
        <span className="text-[10px] font-semibold uppercase tracking-wider text-stone-300">
          {label}
        </span>
        <div className="flex items-center gap-0.5">
          <IconBtn label="Move up" disabled={index === 0} onClick={onUp}>
            <ChevronUp size={15} />
          </IconBtn>
          <IconBtn label="Move down" disabled={index === total - 1} onClick={onDown}>
            <ChevronDown size={15} />
          </IconBtn>
          <IconBtn label="Delete block" onClick={onDelete} danger>
            <Trash2 size={14} />
          </IconBtn>
        </div>
      </div>
      <div className="px-1">{children}</div>
      <div className="mt-1.5 flex justify-center">
        <button
          type="button"
          onClick={onAddTextBelow}
          className="opacity-0 group-hover:opacity-100 transition-opacity inline-flex items-center gap-1 text-[11px] text-stone-400 hover:text-orange-700"
        >
          <Plus size={12} /> Add text below
        </button>
      </div>
    </div>
  );
}

function IconBtn({ label, onClick, disabled, danger, children }) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      disabled={disabled}
      onClick={onClick}
      className={`p-1 rounded-md transition-colors disabled:opacity-30 disabled:cursor-not-allowed ${
        danger ? "text-stone-400 hover:text-red-600 hover:bg-red-50" : "text-stone-400 hover:text-stone-700 hover:bg-stone-100"
      }`}
    >
      {children}
    </button>
  );
}

function EditableDoc({ version, blobs, canSend = false, unlockedNotice = null }) {
  const blobsByName = useMemo(() => new Map((blobs || []).map((b) => [b.name, b])), [blobs]);
  const paletteItems = useMemo(() => buildPaletteItems(blobs || []), [blobs]);
  const BlobNode = useMemo(() => createBlobNode(blobsByName), [blobsByName]);

  const [sugg, setSugg] = useState(null);
  const suggestion = useMemo(() => makeSuggestion({ paletteItems, setSugg }), [paletteItems]);
  const activeEditorRef = useRef(null);

  const [blocks, setBlocks] = useState(() =>
    JSON.parse(JSON.stringify(version.content?.blocks || []))
  );
  const [templateBlocks, setTemplateBlocks] = useState([]);
  const [addOpen, setAddOpen] = useState(false);

  const [saving, setSaving] = useState(false);
  const [savedAt, setSavedAt] = useState(null);
  const [saveError, setSaveError] = useState(null);

  // The document lives in local state behind a manual Save draft button, so
  // until this existed twenty minutes of narrative writing was one stray click
  // or tab close from gone. The Keywords grid already guarded its edits; these
  // editors didn't.
  const [dirty, setDirty] = useState(false);

  useEffect(() => {
    if (!dirty) return undefined;
    const warn = (e) => {
      e.preventDefault();
      e.returnValue = "";
      return "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  useEffect(() => {
    let cancelled = false;
    api(`/reports/${version.id}/template-blocks`)
      .then((d) => !cancelled && setTemplateBlocks(d.blocks || []))
      .catch(() => !cancelled && setTemplateBlocks([]));
    return () => {
      cancelled = true;
    };
  }, [version.id]);

  const onDocChange = useCallback((id, doc) => {
    setBlocks((bs) => {
      const prev = bs.find((b) => b.id === id);
      // NarrativeEditor fires this once on mount with the doc it just
      // built from the block, which is not a user edit — comparing keeps
      // the dirty flag honest so the unload guard doesn't fire on a
      // report nobody touched.
      if (prev && JSON.stringify(prev.doc) === JSON.stringify(doc)) return bs;
      setDirty(true);
      return bs.map((b) => (b.id === id ? { ...b, doc } : b));
    });
  }, []);
  const onFocusEditor = useCallback((editor) => {
    activeEditorRef.current = editor;
  }, []);

  const rowsKey = (block) => (block.type === "backlinks_list" ? "items" : "rows");
  const setRowIncluded = useCallback((blockId, rowIndex, included) => {
    setDirty(true);
    setBlocks((bs) =>
      syncAchievements(
        bs.map((b) => {
          if (b.id !== blockId) return b;
          const key = rowsKey(b);
          const arr = (b[key] || []).map((r, i) => (i === rowIndex ? { ...r, included } : r));
          return { ...b, [key]: arr };
        })
      )
    );
  }, []);
  const setRowsBulk = useCallback((blockId, mode) => {
    setDirty(true);
    setBlocks((bs) =>
      syncAchievements(
        bs.map((b) => {
          if (b.id !== blockId) return b;
          const key = rowsKey(b);
          const arr = (b[key] || []).map((r, i) => {
            const included = mode === "all" ? true : mode === "none" ? false : i < mode;
            return { ...r, included };
          });
          return { ...b, [key]: arr };
        })
      )
    );
  }, []);

  const setClientLogo = useCallback((blockId, dataUri) => {
    setDirty(true);
    setBlocks((bs) => bs.map((b) => (b.id === blockId ? { ...b, clientLogo: dataUri } : b)));
  }, []);

  const setBlockTitle = useCallback((blockId, value) => {
    setDirty(true);
    setBlocks((bs) => bs.map((b) => (b.id === blockId ? { ...b, title: value } : b)));
  }, []);

  const setCellValue = useCallback((blockId, rowIndex, colKey, value) => {
    setDirty(true);
    setBlocks((bs) =>
      bs.map((b) => {
        if (b.id !== blockId) return b;
        const col = (b.columns || []).find((c) => c.key === colKey);
        const isMetric = col && col.kind !== "dim";
        let next = value;
        if (isMetric) {
          const digits = String(value).replace(/[^0-9]/g, "");
          next = digits === "" ? null : Number(digits);
        }
        const rows = (b.rows || []).map((r, i) => {
          if (i !== rowIndex) return r;
          const cells = { ...(r.cells || {}), [colKey]: next };
          if (colKey === "current_rank" || colKey === "previous_rank") {
            const cur = cells.current_rank;
            const prev = cells.previous_rank;
            cells.rank_delta =
              cur === null || cur === undefined || prev === null || prev === undefined
                ? null
                : cur - prev;
          }
          return { ...r, cells };
        });
        return { ...b, rows };
      })
    );
  }, []);

  const setTargetValue = useCallback((blockId, colKey, fieldKey, value) => {
    setDirty(true);
    setBlocks((bs) =>
      bs.map((b) => {
        if (b.id !== blockId) return b;
        const values = { ...(b.values || {}) };
        values[colKey] = { ...(values[colKey] || {}), [fieldKey]: value };
        return { ...b, values };
      })
    );
  }, []);
  const setTargetNotes = useCallback((blockId, value) => {
    setDirty(true);
    setBlocks((bs) => bs.map((b) => (b.id === blockId ? { ...b, notes: value } : b)));
  }, []);

  const setColumnLabel = useCallback((blockId, colKey, value) => {
    setDirty(true);
    setBlocks((bs) =>
      bs.map((b) => {
        if (b.id !== blockId) return b;
        const columns = (b.columns || []).map((c) =>
          c.key === colKey ? { ...c, label: value } : c
        );
        return { ...b, columns };
      })
    );
  }, []);
  const setFreeCell = useCallback((blockId, rowIndex, colKey, value) => {
    setDirty(true);
    setBlocks((bs) =>
      bs.map((b) => {
        if (b.id !== blockId) return b;
        const rows = (b.rows || []).map((r, i) =>
          i === rowIndex ? { ...r, cells: { ...(r.cells || {}), [colKey]: value } } : r
        );
        return { ...b, rows };
      })
    );
  }, []);
  const addEditableRow = useCallback((blockId) => {
    setDirty(true);
    setBlocks((bs) =>
      bs.map((b) => {
        if (b.id !== blockId) return b;
        const max = b.maxRows || 10;
        if ((b.rows || []).length >= max) return b;
        const cells = Object.fromEntries((b.columns || []).map((c) => [c.key, ""]));
        return { ...b, rows: [...(b.rows || []), { cells }] };
      })
    );
  }, []);
  const removeEditableRow = useCallback((blockId, rowIndex) => {
    setDirty(true);
    setBlocks((bs) =>
      bs.map((b) =>
        b.id === blockId ? { ...b, rows: (b.rows || []).filter((_, i) => i !== rowIndex) } : b
      )
    );
  }, []);

  const move = (index, dir) => {
    setDirty(true);
    setBlocks((bs) => {
      const j = index + dir;
      if (j < 0 || j >= bs.length) return bs;
      const next = bs.slice();
      [next[index], next[j]] = [next[j], next[index]];
      return next;
    });
  };
  const remove = (index) => {
    setDirty(true);
    setBlocks((bs) => bs.filter((_, i) => i !== index));
  };
  const addTextAt = (index) => {
    setDirty(true);
    setBlocks((bs) => {
      const next = bs.slice();
      next.splice(index + 1, 0, newFreeTextBlock());
      return next;
    });
  };
  const addTextEnd = () => {
    setDirty(true);
    setBlocks((bs) => [...bs, newFreeTextBlock()]);
  };
  const addHeadingEnd = () => {
    setDirty(true);
    setBlocks((bs) => [...bs, newHeadingBlock()]);
  };
  const reAddSection = (tb) => {
    setDirty(true);
    setBlocks((bs) => [...bs, JSON.parse(JSON.stringify(tb))]);
    setAddOpen(false);
  };

  const insertBlob = (item) => {
    const editor = activeEditorRef.current;
    if (!editor) return;
    editor.chain().focus().insertContent(blobInsertNodes(item)).run();
  };

  const presentIds = useMemo(() => new Set(blocks.map((b) => b.id)), [blocks]);
  const missingSections = templateBlocks.filter((tb) => !presentIds.has(tb.id));

  const save = async () => {
    if (saving) return;
    setSaving(true);
    setSaveError(null);
    try {
      const content = { ...version.content, blocks };
      await api(`/reports/${version.id}/content`, { method: "PATCH", body: { content } });
      setSavedAt(new Date());
      setDirty(false);
    } catch (e) {
      setSaveError(e.message);
      throw e;
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="w-full">
      <div className="sticky top-0 z-30 -mx-6 px-6 py-3 mb-3 flex flex-wrap items-center justify-between gap-3 bg-stone-100/90 backdrop-blur-sm border-b border-stone-200">
        <div>
          <h2 className="text-lg font-bold text-stone-900 font-display">
            Edit report · {monthLabel(version.periodKey)}
          </h2>
          <p className="text-xs text-stone-400">#{version.id} · {version.status}</p>
        </div>
        <div className="flex items-center gap-2">
          {savedAt && !saveError && (
            <span className="text-xs text-emerald-600">Saved {savedAt.toLocaleTimeString()}</span>
          )}
          <DownloadReportButton
            versionId={version.id}
            periodKey={version.periodKey}
            projectName={version.content?.blocks?.find((b) => b.type === "report_header")?.projectName}
            label
            beforeDownload={save}
            onError={setSaveError}
          />
          <button onClick={() => save().catch(() => {})} disabled={saving} className={`${BTN_PRIMARY} px-3 py-1.5`}>
            {saving ? <LoaderCircle size={14} className="animate-spin" /> : <Save size={14} />} {unlockedNotice ? "Save changes" : "Save draft"}
          </button>
        </div>
      </div>

      {/* Only when an Admin has opened something that already left draft. The
          client's copy is whatever was emailed, so a silent correction here
          would leave the two permanently out of step. */}
      {unlockedNotice && (
        <p className="mb-3 text-sm text-amber-800 bg-amber-50 border border-amber-200 rounded-lg px-3 py-2 flex items-start gap-2">
          <AlertTriangle size={15} className="shrink-0 mt-0.5" />
          <span>
            This report is <b>{unlockedNotice}</b>. You can edit it because you're an Admin, but
            {unlockedNotice === "sent"
              ? " the client already has the copy that was emailed — send it again after correcting it, or they won't see the change."
              : " it has already left draft."}
          </span>
        </p>
      )}

      <ErrorNote>{saveError}</ErrorNote>

      <p className="mb-3 text-sm text-stone-500">
        Reorder, delete, and add blocks; edit any text block (type <kbd className="px-1 rounded bg-stone-100 border border-stone-200">/</kbd> to insert data). Keyword ranks are editable here; every other data value is fixed. Edits apply to this report only — correcting a rank here does <strong>not</strong> change the tracked number in the Keywords grid, so fix it there too if it was wrong at the source.
      </p>

      <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_15rem] gap-4">
        <div className="min-w-0 space-y-3">
          {blocks.map((block, i) => {
            const isData = DATA_BLOCK_TYPES.has(block.type);
            const canSelectRows =
              block.type === "data_table" || block.type === "backlinks_list";
            const frameLabel = canSelectRows
              ? "Data · choose rows / move / delete"
              : isData
              ? "Data · move / delete only"
              : block.type === "section_heading"
              ? "Section heading · starts a new page"
              : "Editable text";
            return (
              <BlockFrame
                key={block.id}
                index={i}
                total={blocks.length}
                label={frameLabel}
                onUp={() => move(i, -1)}
                onDown={() => move(i, 1)}
                onDelete={() => remove(i)}
                onAddTextBelow={() => addTextAt(i)}
              >
                {/* Text blocks carry no heading of their own — a heading is its own
                    "Add section" block. Every other non-header block keeps its title. */}
                {block.type !== "report_header" &&
                  block.type !== "narrative" &&
                  block.type !== "section_heading" && (
                    <input
                      type="text"
                      value={block.title || ""}
                      onChange={(e) => setBlockTitle(block.id, e.target.value)}
                      placeholder="Section title"
                      className="w-full mb-2 bg-transparent text-base font-bold text-stone-900 font-display border-0 border-b border-transparent hover:border-stone-200 focus:border-orange-300 focus:outline-none px-0"
                    />
                  )}
                {block.type === "report_header" ? (
                  <HeaderEditor block={block} onSetLogo={setClientLogo} />
                ) : block.type === "section_heading" ? (
                  <input
                    type="text"
                    value={block.title || ""}
                    onChange={(e) => setBlockTitle(block.id, e.target.value)}
                    placeholder="Section heading"
                    className="w-full bg-transparent text-xl font-bold text-stone-900 font-display border-0 border-b border-stone-200 focus:border-orange-400 focus:outline-none px-0 py-1"
                  />
                ) : block.type === "narrative" ? (
                  // The tiptap instance builds its content once, on mount. When
                  // syncAchievements rewrites this block's bullets it bumps
                  // docVersion, and the changed key remounts the editor so the
                  // new list actually appears.
                  <NarrativeEditor
                    key={`${block.id}:${block.docVersion || 0}`}
                    block={block}
                    BlobNode={BlobNode}
                    suggestion={suggestion}
                    onDocChange={onDocChange}
                    onFocusEditor={onFocusEditor}
                  />
                ) : block.type === "data_table" ? (
                  <DataTableBlock
                    block={block}
                    selectable
                    hideTitle
                    editable={block.id === EDITABLE_TABLE_ID}
                    onCellChange={(rowIndex, colKey, value) =>
                      setCellValue(block.id, rowIndex, colKey, value)
                    }
                    onToggleRow={(rowIndex, inc) => setRowIncluded(block.id, rowIndex, inc)}
                    onBulk={(mode) => setRowsBulk(block.id, mode)}
                  />
                ) : block.type === "backlinks_list" ? (
                  <BacklinksBlock
                    block={block}
                    selectable
                    hideTitle
                    onToggleRow={(rowIndex, inc) => setRowIncluded(block.id, rowIndex, inc)}
                    onBulk={(mode) => setRowsBulk(block.id, mode)}
                  />
                ) : block.type === "targets_grid" ? (
                  <TargetsGridEditor
                    block={block}
                    onSetValue={setTargetValue}
                  />
                ) : block.type === "editable_table" ? (
                  <EditableTableBlock
                    block={block}
                    onColumnLabel={setColumnLabel}
                    onCellChange={setFreeCell}
                    onAddRow={addEditableRow}
                    onRemoveRow={removeEditableRow}
                  />
                ) : (
                  <ReadOnlyDataBlock block={block} hideTitle />
                )}
              </BlockFrame>
            );
          })}

          <div className="flex flex-wrap items-center gap-2 pt-1">
            <button onClick={addHeadingEnd} className={`${BTN_GHOST} px-3 py-1.5`}>
              <LayoutGrid size={14} /> Add section
            </button>
            <button onClick={addTextEnd} className={`${BTN_GHOST} px-3 py-1.5`}>
              <Type size={14} /> Add text block
            </button>
            {missingSections.length > 0 && (
              <div className="relative">
                <button
                  onClick={() => setAddOpen((o) => !o)}
                  title="Re-add a removed template section"
                  className={`${BTN_GHOST} px-3 py-1.5`}
                >
                  <Plus size={14} /> Restore section
                  <ChevronDown size={13} className="text-stone-400" />
                </button>
                {addOpen && (
                  <div className="absolute left-0 top-full z-30 mt-1 w-64 max-h-72 overflow-auto rounded-lg border border-stone-200 bg-white shadow-xl py-1">
                    <p className="px-3 py-1 text-[11px] font-semibold uppercase tracking-wide text-stone-400">
                      Removed sections (rebuilt from data)
                    </p>
                    {missingSections.map((tb) => (
                      <button
                        key={tb.id}
                        onClick={() => reAddSection(tb)}
                        className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-sm text-stone-700 hover:bg-orange-50 hover:text-orange-700"
                      >
                        <Plus size={13} className="shrink-0 text-stone-400" />
                        <span className="truncate">{tb.title || tb.type}</span>
                      </button>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>

        <div className="lg:sticky lg:top-4 self-start">
          <BlobPalette items={paletteItems} onInsert={insertBlob} />
          <p className="mt-2 text-[11px] text-stone-400">
            Click a field to insert it into the text block you last edited, or type
            <kbd className="mx-1 px-1 rounded bg-stone-100 border border-stone-200">/</kbd> in a text block.
          </p>
        </div>
      </div>

      <SuggestionMenu sugg={sugg} />
    </div>
  );
}
