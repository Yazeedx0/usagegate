import { lazy } from "react";
import { createBrowserRouter } from "react-router";
import { AppShell } from "./shell/AppShell";
import { LoginPage } from "@/auth/LoginPage";
import { SetupPage } from "@/auth/SetupPage";
import { NotFound } from "./NotFound";
import { RouteError } from "./RouteError";

const page = <T extends object, K extends keyof T>(load: () => Promise<T>, name: K & (T[K] extends React.ComponentType ? K : never)) =>
  lazy(async () => ({ default: (await load())[name] as React.ComponentType }));

const Overview = page(() => import("@/features/overview/OverviewPage"), "OverviewPage");
const Analytics = page(() => import("@/features/analytics/AnalyticsPage"), "AnalyticsPage");
const Requests = page(() => import("@/features/requests/RequestsPage"), "RequestsPage");
const Agent = page(() => import("@/features/agent/AgentWorkspace"), "AgentWorkspace");
const Budgets = page(() => import("@/features/budgets/BudgetsPage"), "BudgetsPage");
const Customers = page(() => import("@/features/dimensions/DimensionPage"), "CustomersPage");
const Projects = page(() => import("@/features/dimensions/DimensionPage"), "ProjectsPage");
const Leases = page(() => import("@/features/leases/ClientLeasesPage"), "ClientLeasesPage");
const Ledger = page(() => import("@/features/ledger/LedgerPage"), "LedgerPage");
const Reconciliation = page(() => import("@/features/reconciliation/ReconciliationPage"), "ReconciliationPage");
const Uncertain = page(() => import("@/features/uncertain/UncertainPage"), "UncertainPage");
const Providers = page(() => import("@/features/providers/ProvidersPage"), "ProvidersPage");
const Pricing = page(() => import("@/features/pricing/PricingPage"), "PricingPage");
const Health = page(() => import("@/features/health/HealthPage"), "HealthPage");
const Alerts = page(() => import("@/features/alerts/AlertsPage"), "AlertsPage");
const Keys = page(() => import("@/features/admin/KeysPage"), "KeysPage");
const Team = page(() => import("@/features/admin/TeamPage"), "TeamPage");
const Audit = page(() => import("@/features/admin/AuditPage"), "AuditPage");
const DesignLab = page(() => import("@/features/design-lab/DesignLabPage"), "DesignLabPage");
const Settings = page(() => import("@/features/admin/SettingsPage"), "SettingsPage");

export const router = createBrowserRouter([
  { path: "/login", element: <LoginPage /> },
  { path: "/setup", element: <SetupPage /> },
  // Isolated from the product: no shell, no API calls, fixed sample data only.
  { path: "/design-lab", element: <DesignLab />, errorElement: <RouteError /> },
  {
    element: <AppShell />,
    errorElement: <RouteError />,
    children: [
      { index: true, element: <Overview /> },
      { path: "analytics", element: <Analytics /> },
      { path: "requests", element: <Requests /> },
      { path: "agent", element: <Agent /> },
      { path: "budgets", element: <Budgets /> },
      { path: "customers", element: <Customers /> },
      { path: "projects", element: <Projects /> },
      { path: "leases", element: <Leases /> },
      { path: "ledger", element: <Ledger /> },
      { path: "reconciliation", element: <Reconciliation /> },
      { path: "uncertain", element: <Uncertain /> },
      { path: "providers", element: <Providers /> },
      { path: "pricing", element: <Pricing /> },
      { path: "health", element: <Health /> },
      { path: "alerts", element: <Alerts /> },
      { path: "keys", element: <Keys /> },
      { path: "team", element: <Team /> },
      { path: "audit", element: <Audit /> },
      { path: "settings", element: <Settings /> },
      { path: "*", element: <NotFound /> },
    ],
  },
]);
