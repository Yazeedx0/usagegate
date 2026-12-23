import { useT } from "@/i18n";
import { useEffect } from "react";
import { useNavigate } from "react-router";
import { Modal } from "@/design/overlay";
import { Kbd } from "@/design/primitives";
import { useUi } from "@/state/ui";
import { ALL_NAV } from "../nav";

const isTyping = (t: EventTarget | null) => {
  const el = t as HTMLElement | null;
  return !!el && (el.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName));
};

export function useGlobalShortcuts() {
  const navigate = useNavigate();
  useEffect(() => {
    let pending: string | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const onKey = (e: KeyboardEvent) => {
      const ui = useUi.getState();
      const mod = e.metaKey || e.ctrlKey;
      if (mod && e.key.toLowerCase() === "k") {
        e.preventDefault();
        ui.setPaletteOpen(!ui.paletteOpen);
        return;
      }
      if (mod && e.key.toLowerCase() === "j") {
        e.preventDefault();
        ui.setAgentOpen(!ui.agentOpen);
        return;
      }
      if (mod || e.altKey || isTyping(e.target)) return;
      if (pending === "g") {
        pending = null;
        const target = ALL_NAV.find((n) => n.shortcut === `G ${e.key.toUpperCase()}`);
        if (target) {
          e.preventDefault();
          navigate(target.path);
        }
        return;
      }
      if (e.key === "g") {
        pending = "g";
        clearTimeout(timer);
        timer = setTimeout(() => (pending = null), 900);
      } else if (e.key === "?") {
        ui.setShortcutsOpen(true);
      } else if (e.key === "[") {
        ui.toggleSidebar();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      clearTimeout(timer);
    };
  }, [navigate]);
}

const GROUPS: { title: string; items: [string[], string][] }[] = [
  { title: "General", items: [[["⌘", "K"], "Command palette"], [["⌘", "J"], "Toggle agent panel"], [["?"], "This help"], [["["], "Collapse sidebar"]] },
  { title: "Navigation", items: ALL_NAV.filter((n) => n.shortcut).map((n) => [n.shortcut!.split(" "), n.label] as [string[], string]) },
  { title: "Tables", items: [[["↑", "↓"], "Move between rows (or j / k)"], [["Enter"], "Open the focused row"], [["Space"], "Select row"]] },
  { title: "Agent", items: [[["Enter"], "Send"], [["Shift", "Enter"], "New line"], [["Esc"], "Stop generating"]] },
];

export function ShortcutsDialog() {
  const t = useT();
  const open = useUi((s) => s.shortcutsOpen);
  const setOpen = useUi((s) => s.setShortcutsOpen);
  return (
    <Modal open={open} onOpenChange={setOpen} title={t("Keyboard shortcuts")} width="max-w-2xl">
      <div className="grid gap-6 sm:grid-cols-2">
        {GROUPS.map((g) => (
          <div key={g.title}>
            <div className="eyebrow mb-2">{t(g.title)}</div>
            <ul className="space-y-1.5">
              {g.items.map(([keys, label]) => (
                <li key={label} className="flex items-center justify-between gap-3 text-sm">
                  <span className="text-fg-2">{t(label)}</span>
                  <span className="flex gap-1">{keys.map((k) => <Kbd key={k}>{k}</Kbd>)}</span>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </div>
    </Modal>
  );
}
