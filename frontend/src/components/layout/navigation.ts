import { Activity, BellRing, BookOpen, CalendarClock, Database, FlaskConical, FolderKanban, Grid2x2, Layers, Newspaper, Settings, TrendingUp, WalletCards } from "lucide-react";
import { CorrelationIcon, DeskIcon, PaperIcon, PayoffIcon, ReportIcon, ResearchChat } from "./ResearchIcons";

export const NAVIGATION_ITEMS = [
  { id: "agent", to: "/", icon: ResearchChat },
  { id: "desk", to: "/desk", icon: DeskIcon },
  { id: "projects", to: "/projects", icon: FolderKanban },
  { id: "news", to: "/news", icon: Newspaper },
  { id: "reports", to: "/reports", icon: ReportIcon },
  { id: "paperTrading", to: "/paper-trading", icon: PaperIcon },
  { id: "portfolio", to: "/portfolio", icon: WalletCards },
  { id: "alphaZoo", to: "/alpha-zoo", icon: Layers },
  { id: "researchLab", to: "/research-lab", icon: FlaskConical },
  { id: "optionsLab", to: "/options", icon: PayoffIcon },
  { id: "correlation", to: "/correlation", icon: CorrelationIcon },
  // Local custom ⑧/⑨: the two chart workbench pages. Their own slots are
  // deliberate -- a view reachable only by typing the URL is a view nobody
  // finds, which is the complaint that closed ⑨.
  { id: "proChart", to: "/pro-chart", icon: TrendingUp },
  { id: "multiChart", to: "/multi-chart", icon: Grid2x2 },
  { id: "scheduled", to: "/scheduled", icon: CalendarClock },
  { id: "runtime", to: "/runtime", icon: Activity },
  // Local custom ㉑/㊱/㉔: alerting, the local bar warehouse, and the manual.
  { id: "alerts", to: "/alerts", icon: BellRing },
  { id: "warehouse", to: "/warehouse", icon: Database },
  { id: "help", to: "/help", icon: BookOpen },
  { id: "settings", to: "/settings", icon: Settings },
] as const;

export type NavigationItem = typeof NAVIGATION_ITEMS[number];

export function isNavigationActive(to: string, pathname: string): boolean {
  return to === "/" ? pathname === "/" || pathname === "/agent"
    : pathname === to || pathname.startsWith(`${to}/`);
}
