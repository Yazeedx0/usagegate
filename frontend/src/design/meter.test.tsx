import { render } from "@testing-library/react";
import { expect, it } from "vitest";
import { Meter } from "./data";

// The server's spent counter already includes provisional entries, so adding them again overstated usage.
it("does not count provisional spend twice", () => {
  const { container } = render(<Meter limit={100n} spent={50n} provisional={20n} />);
  const widths = [...container.querySelectorAll<HTMLElement>("[style*='width']")].map((e) => e.style.width);
  expect(widths).toEqual(["30%", "20%"]);
});
