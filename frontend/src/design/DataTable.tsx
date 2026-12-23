import { Tx } from "@/i18n";
import {
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type ColumnDef,
  type RowSelectionState,
  type SortingState,
  type VisibilityState,
} from "@tanstack/react-table";
import { ArrowDown, ArrowUp, ChevronLeft, ChevronRight, Columns3 } from "lucide-react";
import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { cn } from "@/lib/cn";
import { Menu, MenuContent, MenuLabel, MenuTrigger } from "./overlay";
import { Button } from "./primitives";
import { Skeleton } from "./primitives";
import { DropdownMenu } from "radix-ui";

export interface DataTableProps<T> {
  data: T[];
  columns: ColumnDef<T, unknown>[];
  loading?: boolean;
  empty?: ReactNode;
  onRowClick?: (row: T) => void;
  rowId: (row: T) => string;
  activeId?: string | null;
  /** Client-side sorting of the current page unless manualSorting is enabled. */
  sortable?: boolean;
  sorting?: SortingState;
  onSortingChange?: (sorting: SortingState) => void;
  manualSorting?: boolean;
  selectable?: boolean;
  onSelectionChange?: (ids: string[]) => void;
  columnVisibility?: VisibilityState;
  onColumnVisibilityChange?: (v: VisibilityState) => void;
  /** Compact card rendering below the md breakpoint. */
  mobileRow?: (row: T) => ReactNode;
  className?: string;
  dense?: boolean;
  label: string;
  footer?: ReactNode;
}

export function DataTable<T>({
  data,
  columns,
  loading,
  empty,
  onRowClick,
  rowId,
  activeId,
  sortable = true,
  sorting: controlledSorting,
  onSortingChange,
  manualSorting = false,
  selectable,
  onSelectionChange,
  columnVisibility,
  onColumnVisibilityChange,
  mobileRow,
  className,
  dense,
  label,
  footer,
}: DataTableProps<T>) {
  const [internalSorting, setInternalSorting] = useState<SortingState>([]);
  const sorting = controlledSorting ?? internalSorting;
  const [selection, setSelection] = useState<RowSelectionState>({});
  const [focused, setFocused] = useState(-1);
  const bodyRef = useRef<HTMLTableSectionElement>(null);

  const table = useReactTable<T>({
    data,
    columns,
    getRowId: rowId,
    state: { sorting, rowSelection: selection, ...(columnVisibility ? { columnVisibility } : {}) },
    onSortingChange: (updater) => {
      const next = typeof updater === "function" ? updater(sorting) : updater;
      if (onSortingChange) onSortingChange(next);
      else setInternalSorting(next);
    },
    onRowSelectionChange: setSelection,
    onColumnVisibilityChange: (updater) => {
      if (!onColumnVisibilityChange) return;
      const next = typeof updater === "function" ? updater(columnVisibility ?? {}) : updater;
      onColumnVisibilityChange(next);
    },
    enableRowSelection: selectable,
    enableSorting: sortable,
    manualSorting,
    columnResizeMode: "onChange",
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  });

  useEffect(() => {
    onSelectionChange?.(Object.keys(selection).filter((k) => selection[k]));
  }, [selection, onSelectionChange]);

  const rows = table.getRowModel().rows;

  const onKeyDown = (e: KeyboardEvent<HTMLTableSectionElement>) => {
    if (!rows.length) return;
    if (e.key === "ArrowDown" || e.key === "j") {
      e.preventDefault();
      setFocused((f) => Math.min(rows.length - 1, f + 1));
    } else if (e.key === "ArrowUp" || e.key === "k") {
      e.preventDefault();
      setFocused((f) => Math.max(0, f - 1));
    } else if (e.key === "Enter" && focused >= 0 && onRowClick) {
      e.preventDefault();
      onRowClick(rows[focused]!.original);
    } else if (e.key === " " && selectable && focused >= 0) {
      e.preventDefault();
      rows[focused]!.toggleSelected();
    }
  };

  useEffect(() => {
    if (focused < 0) return;
    const el = bodyRef.current?.querySelectorAll("tr")[focused];
    el?.focus({ preventScroll: false });
  }, [focused]);

  const rowPad = dense ? "h-[var(--table-row-height)]" : "h-10";

  return (
    <div className={cn("flex min-w-0 flex-col", className)}>
      {mobileRow ? (
        <ul className="divide-y divide-line md:hidden" aria-label={label}>
          {loading
            ? Array.from({ length: 6 }, (_, i) => <li key={i} className="p-3"><Skeleton className="h-10 w-full" /></li>)
            : data.length === 0
              ? <li>{empty}</li>
              : data.map((row) => (
                  <li key={rowId(row)}>
                    <button type="button" className="w-full px-3 py-3 text-start hover:bg-bg-2" onClick={() => onRowClick?.(row)}>
                      {mobileRow(row)}
                    </button>
                  </li>
                ))}
        </ul>
      ) : null}
      <div className={cn("relative min-w-0 overflow-x-auto", mobileRow && "hidden md:block")}>
        <table className="w-full border-separate border-spacing-0 text-sm" style={{ minWidth: table.getTotalSize() }} aria-label={label} aria-rowcount={data.length}>
          <thead className="sticky top-0 z-10 bg-bg-1">
            {table.getHeaderGroups().map((hg) => (
              <tr key={hg.id}>
                {selectable ? (
                  <th className="w-8 border-b border-line px-3 text-start">
                    <input type="checkbox" aria-label="Select all rows" className="accent-[var(--accent)]" checked={table.getIsAllRowsSelected()} onChange={table.getToggleAllRowsSelectedHandler()} />
                  </th>
                ) : null}
                {hg.headers.map((h) => {
                  const meta = h.column.columnDef.meta as { align?: "right" } | undefined;
                  const sorted = h.column.getIsSorted();
                  return (
                    <th
                      key={h.id}
                      style={{ width: h.getSize() }}
                      aria-sort={sorted === "asc" ? "ascending" : sorted === "desc" ? "descending" : undefined}
                      className={cn("group relative h-8 select-none whitespace-nowrap border-b border-line px-3 text-xs font-[550] text-fg-3", meta?.align === "right" ? "text-end" : "text-start")}
                    >
                      {h.isPlaceholder ? null : h.column.getCanSort() ? (
                        <button type="button" onClick={h.column.getToggleSortingHandler()} className={cn("inline-flex items-center gap-1 hover:text-fg-1", meta?.align === "right" && "flex-row-reverse")}>
                          {typeof h.column.columnDef.header === "string" ? <Tx>{h.column.columnDef.header}</Tx> : flexRender(h.column.columnDef.header, h.getContext())}
                          {sorted === "asc" ? <ArrowUp className="size-3" /> : sorted === "desc" ? <ArrowDown className="size-3" /> : null}
                        </button>
                      ) : (
                        typeof h.column.columnDef.header === "string" ? <Tx>{h.column.columnDef.header}</Tx> : flexRender(h.column.columnDef.header, h.getContext())
                      )}
                      {h.column.getCanResize() ? (
                        <div
                          onMouseDown={h.getResizeHandler()}
                          onTouchStart={h.getResizeHandler()}
                          onDoubleClick={() => h.column.resetSize()}
                          role="separator"
                          aria-orientation="vertical"
                          aria-label={`Resize ${String(h.column.columnDef.header ?? h.id)}`}
                          className={cn("absolute end-0 top-1.5 bottom-1.5 w-1 cursor-col-resize rounded bg-line-strong opacity-0 group-hover:opacity-100", h.column.getIsResizing() && "bg-accent opacity-100")}
                        />
                      ) : null}
                    </th>
                  );
                })}
              </tr>
            ))}
          </thead>
          <tbody ref={bodyRef} onKeyDown={onKeyDown}>
            {loading
              ? Array.from({ length: 10 }, (_, i) => (
                  <tr key={i}>
                    {selectable ? <td className="border-b border-line/70 px-3"><Skeleton className="size-3.5" /></td> : null}
                    {table.getVisibleLeafColumns().map((c) => (
                      <td key={c.id} className={cn("border-b border-line/70 px-3", rowPad)}><Skeleton className="h-3.5 w-[70%]" /></td>
                    ))}
                  </tr>
                ))
              : rows.length === 0
                ? <tr><td colSpan={table.getVisibleLeafColumns().length + (selectable ? 1 : 0)}>{empty}</td></tr>
                : rows.map((row, index) => {
                    const id = row.id;
                    return (
                      <tr
                        key={id}
                        tabIndex={index === Math.max(0, focused) ? 0 : -1}
                        aria-selected={row.getIsSelected() || activeId === id || undefined}
                        onClick={() => {
                          setFocused(index);
                          onRowClick?.(row.original);
                        }}
                        onFocus={() => setFocused(index)}
                        className={cn(
                          "group/row outline-none transition-colors",
                          onRowClick && "cursor-pointer",
                          activeId === id ? "bg-accent-soft/60" : "hover:bg-bg-2 focus-visible:bg-bg-3",
                          row.getIsSelected() && "bg-bg-3",
                        )}
                      >
                        {selectable ? (
                          <td className="border-b border-line/70 px-3" onClick={(e) => e.stopPropagation()}>
                            <input type="checkbox" aria-label="Select row" className="accent-[var(--accent)]" checked={row.getIsSelected()} onChange={row.getToggleSelectedHandler()} />
                          </td>
                        ) : null}
                        {row.getVisibleCells().map((cell) => {
                          const meta = cell.column.columnDef.meta as { align?: "right" } | undefined;
                          return (
                            <td
                              key={cell.id}
                              style={{ width: cell.column.getSize(), maxWidth: cell.column.getSize() }}
                              className={cn("truncate border-b border-line/70 px-3 text-fg-1", rowPad, meta?.align === "right" && "text-end")}
                            >
                              {flexRender(cell.column.columnDef.cell, cell.getContext())}
                            </td>
                          );
                        })}
                      </tr>
                    );
                  })}
          </tbody>
        </table>
      </div>
      {footer}
    </div>
  );
}

export function ColumnPicker<T>({ columns, visibility, onChange }: { columns: ColumnDef<T, unknown>[]; visibility: VisibilityState; onChange: (v: VisibilityState) => void }) {
  return (
    <Menu>
      <MenuTrigger asChild>
        <Button size="sm" variant="outline" icon={<Columns3 className="size-3.5" />}>Columns</Button>
      </MenuTrigger>
      <MenuContent className="w-56">
        <MenuLabel>Visible columns</MenuLabel>
        {columns.map((c) => {
          const id = (c.id ?? (c as { accessorKey?: string }).accessorKey) as string;
          if (!id || (c.meta as { fixed?: boolean } | undefined)?.fixed) return null;
          return (
            <DropdownMenu.CheckboxItem
              key={id}
              checked={visibility[id] !== false}
              onCheckedChange={(v) => onChange({ ...visibility, [id]: Boolean(v) })}
              onSelect={(e) => e.preventDefault()}
              className="flex h-8 cursor-default items-center gap-2 rounded-md px-2 text-sm text-fg-1 outline-none data-[highlighted]:bg-bg-3"
            >
              <span className={cn("flex size-3.5 items-center justify-center rounded-[3px] border", visibility[id] !== false ? "border-accent bg-accent text-accent-fg" : "border-line-strong")}>
                {visibility[id] !== false ? "✓" : null}
              </span>
              {typeof c.header === "string" ? c.header : id}
            </DropdownMenu.CheckboxItem>
          );
        })}
      </MenuContent>
    </Menu>
  );
}

export function CursorPager({ count, nextCursor, onNext, onPrevious, canPrevious, loading, offset = 0 }: { count: number; nextCursor?: string | null; onNext: () => void; onPrevious: () => void; canPrevious: boolean; loading?: boolean; offset?: number }) {
  return (
    <div className="flex items-center justify-between gap-3 border-t border-line px-3 py-2 text-xs text-fg-3">
      <span className="num">{count === 0 ? "No rows" : `Rows ${offset + 1}–${offset + count}`}{nextCursor ? " · more available" : ""}</span>
      <div className="flex items-center gap-1">
        <Button size="xs" variant="ghost" disabled={!canPrevious || loading} onClick={onPrevious} icon={<ChevronLeft className="size-3.5" />}>Previous</Button>
        <Button size="xs" variant="ghost" disabled={!nextCursor || loading} onClick={onNext}>Next<ChevronRight className="size-3.5" /></Button>
      </div>
    </div>
  );
}

export function Pager({ offset, limit, count, more, onChange, loading }: { offset: number; limit: number; count: number; more: boolean; onChange: (offset: number) => void; loading?: boolean }) {
  return (
    <div className="flex items-center justify-between gap-3 border-t border-line px-3 py-2 text-xs text-fg-3">
      <span className="tabular">
        {count === 0 ? "No rows" : <>Rows <span className="text-fg-1">{offset + 1}–{offset + count}</span>{more ? " · more available" : ""}</>}
      </span>
      <div className="flex items-center gap-1">
        <Button size="xs" variant="ghost" disabled={offset === 0 || loading} onClick={() => onChange(Math.max(0, offset - limit))} icon={<ChevronLeft className="size-3.5" />}>Previous</Button>
        <Button size="xs" variant="ghost" disabled={!more || loading} onClick={() => onChange(offset + limit)}>Next<ChevronRight className="size-3.5" /></Button>
      </div>
    </div>
  );
}
