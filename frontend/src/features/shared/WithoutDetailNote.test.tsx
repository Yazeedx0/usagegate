import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import type { Totals } from "@/api/types";
import { TooltipProvider } from "@/design/overlay";
import { WithoutDetailNote } from "./WithoutDetailNote";

const totals = (extra: Partial<Totals>) => ({ confirmed_nano: "0", ...extra }) as Totals;

it("renders nothing while no request lost its detail", () => {
  const { container } = render(<WithoutDetailNote totals={totals({})} />);
  expect(container).toBeEmptyDOMElement();
});

it("states the count and the amount (above 2^53 nano, shown to the cent), and says they are not included", () => {
  render(<TooltipProvider><WithoutDetailNote totals={totals({ requests_without_detail: 3, nano_without_detail: "9007199254740993" })} /></TooltipProvider>);
  const note = screen.getByTestId("without-detail");
  expect(note).toHaveTextContent("3 requests");
  expect(note).toHaveTextContent("not included");
  expect(note).toHaveTextContent("$9,007,199.25");
});
