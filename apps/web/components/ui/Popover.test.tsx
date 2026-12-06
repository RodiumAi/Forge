import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { MenuItem, Popover } from "./Popover";

/** jsdom has no layout: give the anchor a position so the room above or below it is known. */
function anchorAt(rect: { top: number; bottom: number }) {
  return vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue({
    ...rect,
    left: 0,
    right: 0,
    width: 0,
    height: rect.bottom - rect.top,
    x: 0,
    y: rect.top,
    toJSON: () => ({}),
  } as DOMRect);
}

function renderList(props: { fit?: number; side?: "top" | "bottom" }) {
  render(
    <Popover trigger={<button type="button">Open</button>} role="listbox" label="Models" {...props}>
      <MenuItem role="option">One</MenuItem>
    </Popover>,
  );
  fireEvent.click(screen.getByText("Open"));
  return screen.getByRole("listbox");
}

afterEach(() => vi.restoreAllMocks());

describe("Popover fit", () => {
  it("leaves the height alone without fit", () => {
    anchorAt({ top: 400, bottom: 430 });
    expect(renderList({ side: "top" }).style.maxHeight).toBe("");
  });

  it("caps a panel opening upwards at the room above the trigger", () => {
    anchorAt({ top: 422, bottom: 460 });
    const panel = renderList({ fit: 440, side: "top" });
    expect(panel.style.maxHeight).toBe("398px");
    expect(panel.style.overflowY).toBe("auto");
  });

  it("never goes past the cap when there is plenty of room", () => {
    anchorAt({ top: 900, bottom: 930 });
    expect(renderList({ fit: 440, side: "top" }).style.maxHeight).toBe("440px");
  });

  it("uses the room below the trigger for a panel opening downwards", () => {
    vi.spyOn(window, "innerHeight", "get").mockReturnValue(700);
    anchorAt({ top: 100, bottom: 140 });
    expect(renderList({ fit: 440, side: "bottom" }).style.maxHeight).toBe("440px");
  });

  it("keeps a usable height when the trigger is at the very edge", () => {
    anchorAt({ top: 40, bottom: 70 });
    expect(renderList({ fit: 440, side: "top" }).style.maxHeight).toBe("160px");
  });
});
