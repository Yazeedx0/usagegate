import { ArrowLeft, FlaskConical } from "lucide-react";
import { Link, useSearchParams } from "react-router";
import { Button, Segmented } from "@/design/primitives";
import { Badge } from "@/design/status";
import { cn } from "@/lib/cn";
import { useUi } from "@/state/ui";
import { DAYS, POSITION } from "./fixture";
import { Finance } from "./Finance";
import { Intelligence } from "./Intelligence";
import { Precision } from "./Precision";
import { Terminal } from "./Terminal";
import { usd } from "./shared";

const DIRECTIONS = {
  terminal: {
    name: "Terminal",
    View: Terminal,
    idea: "A text console. Every fact is one line, numbers line up on dotted leaders, and a command line answers questions.",
    strong: "Fastest for people who live in a shell. Very dense. Works well in small panes.",
    weak: "Hard for finance readers who do not use a terminal. Charts are coarse by design.",
  },
  precision: {
    name: "Precision",
    View: Precision,
    idea: "An instrument panel. One large figure, hairline grids, and a day scrubber that reads out every value.",
    strong: "Calm, clear hierarchy. The scrubber answers 'what happened on that day' without leaving the page.",
    weak: "Treats the four money states as equal tiles, so the relation between them is left to the reader.",
  },
  finance: {
    name: "Finance",
    View: Finance,
    idea: "A statement of position. The budget is an equation: limit, less four separate commitments, equals available.",
    strong: "Every dollar has exactly one place. Held, uncertain, provisional and confirmed stay separate by construction, and unpriced is stated as a count.",
    weak: "Less visual drama. Trends are secondary, so it pairs with the existing spend chart rather than replacing it.",
  },
  intelligence: {
    name: "Intelligence",
    View: Intelligence,
    idea: "Narrative first. The page opens with a sentence about what changed and uses the chart as evidence.",
    strong: "Fastest path from 'something is off' to a cause. Good for people who open the console only when asked.",
    weak: "Sentences need careful wording and translation. In this lab the answers are computed from the sample, not from a model.",
  },
} as const;
type Direction = keyof typeof DIRECTIONS;

const isDirection = (v: string | null): v is Direction => v !== null && v in DIRECTIONS;

/**
 * Design Lab. Four original Overview directions on one fixed data set. It is separate from the
 * product: no shell, no API calls, and it changes nothing until the preview is turned on.
 */
export function DesignLabPage() {
  const [params, setParams] = useSearchParams();
  const direction: Direction = isDirection(params.get("d")) ? (params.get("d") as Direction) : "finance";
  const theme = params.get("theme") === "dark" ? "dark" : "light";
  const phone = params.get("frame") === "phone";
  const designPreview = useUi((s) => s.designPreview);
  const setDesignPreview = useUi((s) => s.setDesignPreview);
  const set = (key: string, value: string) => setParams((p) => { p.set(key, value); return p; }, { replace: true });
  const { View, name, idea, strong, weak } = DIRECTIONS[direction];

  return (
    <div className="min-h-full bg-bg-0 text-fg-1">
      <header className="border-b border-line bg-bg-shell">
        <div className="mx-auto flex max-w-[1180px] flex-wrap items-center gap-3 px-4 py-3">
          <Link to="/" className="flex items-center gap-1.5 text-sm text-fg-2 hover:text-fg-1"><ArrowLeft className="size-4 rtl:rotate-180" />Back to console</Link>
          <span className="ms-auto flex items-center gap-2"><FlaskConical className="size-4 text-accent" /><span className="text-sm font-[600]">Design Lab</span></span>
        </div>
      </header>

      <main id="main" className="mx-auto max-w-[1180px] px-4 py-6" tabIndex={-1}>
        <h1 className="text-2xl font-[600] tracking-[-0.02em]">Four directions for the Overview</h1>
        <p className="mt-1 max-w-[70ch] text-sm text-fg-2">
          All four show the same facts. Choose one to preview in the console, or keep the established design. Nothing changes until you turn the preview on, and you can turn it off at any time.
        </p>
        <p role="note" className="mt-3 inline-flex flex-wrap items-center gap-2 rounded-md border border-line bg-bg-1 px-3 py-2 text-xs text-fg-2">
          <Badge tone="provisional">Sample data</Badge>
          Fixed values for a made-up organization: {usd(POSITION.confirmed)} confirmed over {DAYS.length} days, {usd(POSITION.limit, 0)} limit. No server is called.
        </p>

        <div className="mt-6 flex flex-wrap items-center gap-3">
          <Segmented label="Direction" value={direction} onChange={(v: Direction) => set("d", v)} options={(Object.keys(DIRECTIONS) as Direction[]).map((k) => ({ value: k, label: DIRECTIONS[k].name }))} />
          <Segmented label="Lab theme" value={theme} onChange={(v) => set("theme", v)} options={[{ value: "light", label: "Light" }, { value: "dark", label: "Dark" }]} />
          <Segmented label="Frame" value={phone ? "phone" : "desktop"} onChange={(v) => set("frame", v)} options={[{ value: "desktop", label: "Desktop" }, { value: "phone", label: "Phone 390" }]} />
        </div>

        <section className="mt-5 grid gap-x-8 gap-y-3 text-sm md:grid-cols-3" aria-label={`About ${name}`}>
          <div><h2 className="eyebrow">The idea</h2><p className="mt-1 text-fg-2">{idea}</p></div>
          <div><h2 className="eyebrow">Strong at</h2><p className="mt-1 text-fg-2">{strong}</p></div>
          <div><h2 className="eyebrow">Weaker at</h2><p className="mt-1 text-fg-2">{weak}</p></div>
        </section>

        <div data-theme={theme} className="mt-6 rounded-xl border border-line bg-bg-0 p-3 text-fg-1 md:p-6" data-testid="lab-frame">
          <div className={cn("mx-auto w-full", phone && "max-w-[390px]")}>
            <View />
          </div>
        </div>

        <section className="mt-8 flex flex-wrap items-center gap-3 border-t border-line pt-5" aria-label="Preview in the console">
          <div className="min-w-[260px] flex-1">
            <h2 className="text-sm font-[600]">Preview across the console</h2>
            <p className="mt-1 text-sm text-fg-2">
              The Finance direction is available as a preview. It changes colors, corners and shadows on every page, and adds a position statement to the Overview. It is off by default.
            </p>
            <p className="mt-1 text-sm text-fg-2">
              Our assessment: Finance fits this product best, because it makes the separation of confirmed, provisional, uncertain and held money the structure of the page. The choice is yours.
            </p>
          </div>
          <Button variant={designPreview ? "outline" : "primary"} onClick={() => setDesignPreview(!designPreview)}>{designPreview ? "Turn the preview off" : "Turn the preview on"}</Button>
          <Link to="/" className="text-sm text-accent hover:underline">Open the Overview</Link>
        </section>
      </main>
    </div>
  );
}
