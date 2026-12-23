import {
  Activity,
  BadgeDollarSign,
  BarChart3,
  Bell,
  BookOpenCheck,
  Boxes,
  Building2,
  CircleHelp,
  FolderKanban,
  Gauge,
  Handshake,
  KeyRound,
  LayoutDashboard,
  ListTree,
  type LucideIcon,
  Receipt,
  ScrollText,
  Settings,
  Sparkles,
  Tags,
  Users,
  Wallet,
} from "lucide-react";

export interface NavItem {
  path: string;
  label: string;
  icon: LucideIcon;
  keywords?: string;
  adminOnly?: boolean;
  shortcut?: string;
}

export interface NavGroup {
  label: string;
  items: NavItem[];
}

export const NAV: NavGroup[] = [
  {
    label: "Workspace",
    items: [
      { path: "/", label: "Overview", icon: LayoutDashboard, keywords: "home dashboard spend summary", shortcut: "G O" },
      { path: "/analytics", label: "Analytics", icon: BarChart3, keywords: "explore cost breakdown chart export", shortcut: "G A" },
      { path: "/requests", label: "Requests", icon: ListTree, keywords: "trace reservation admission attempt", shortcut: "G R" },
      { path: "/agent", label: "AI Agent", icon: Sparkles, keywords: "finops assistant investigate ask", shortcut: "G I" },
    ],
  },
  {
    label: "Financial operations",
    items: [
      { path: "/budgets", label: "Budgets", icon: Wallet, keywords: "limits hierarchy enforcement", shortcut: "G B" },
      { path: "/customers", label: "Customers", icon: Building2, keywords: "tenant customer spend" },
      { path: "/projects", label: "Projects", icon: FolderKanban, keywords: "project spend" },
      { path: "/leases", label: "Client Leases", icon: Handshake, keywords: "failure policy fail open offline outage reserved capacity" },
      { path: "/ledger", label: "Financial Ledger", icon: BookOpenCheck, keywords: "journal postings debit credit", shortcut: "G L" },
      { path: "/reconciliation", label: "Reconciliation", icon: Receipt, keywords: "invoice billing provider discrepancy" },
      { path: "/uncertain", label: "Uncertain Charges", icon: CircleHelp, keywords: "exposure provisional writeoff unpriced" },
    ],
  },
  {
    label: "Infrastructure",
    items: [
      { path: "/providers", label: "Providers & Models", icon: Boxes, keywords: "openai anthropic gemini capability" },
      { path: "/pricing", label: "Pricing", icon: Tags, keywords: "catalog price rules override" },
      { path: "/health", label: "System Health", icon: Activity, keywords: "latency backlog durability worker" },
      { path: "/alerts", label: "Alerts", icon: Bell, keywords: "notifications threshold webhook" },
    ],
  },
  {
    label: "Administration",
    items: [
      { path: "/keys", label: "API Keys", icon: KeyRound, keywords: "credentials token rotate revoke", adminOnly: true },
      { path: "/team", label: "Team & Access", icon: Users, keywords: "users roles permissions sessions", adminOnly: true },
      { path: "/audit", label: "Audit Log", icon: ScrollText, keywords: "history changes", adminOnly: true },
      { path: "/settings", label: "Settings", icon: Settings, keywords: "organization password preferences", },
    ],
  },
];

export const ALL_NAV = NAV.flatMap((g) => g.items.map((i) => ({ ...i, group: g.label })));

export function navFor(pathname: string) {
  const exact = ALL_NAV.find((i) => i.path === pathname);
  if (exact) return exact;
  return ALL_NAV.filter((i) => i.path !== "/" && pathname.startsWith(i.path)).sort((a, b) => b.path.length - a.path.length)[0];
}

export const BRAND_ICONS = { Gauge, BadgeDollarSign };
