import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { DraftQuotePublic } from "@/lib/api/client";

import { QuotationDrawer } from "./quotation-drawer";
import type { DraftQuoteController } from "./use-draft-quote";

function draft(version: number, firstQuantity: number, secondQuantity: number): DraftQuotePublic {
  const line = (id: string, sku: string, quantity: number) => ({
    availability: "in_stock" as const,
    availability_notice: "Available.",
    created_at: "2026-11-20T12:00:00Z",
    id,
    indicative_line_subtotal_usd: String(quantity * 12),
    indicative_unit_price_usd: "12.00",
    product_id: sku,
    product_name: sku,
    quantity_sufficient: true,
    requested_quantity: quantity,
    sales_unit: "Box",
    selector_attributes: {},
    sku,
    updated_at: "2026-11-20T12:00:00Z",
  });
  return {
    created_at: "2026-11-20T12:00:00Z",
    id: "draft-id",
    indicative_total_usd: String((firstQuantity + secondQuantity) * 12),
    lines: [line("line-a", "SKU-A", firstQuantity), line("line-b", "SKU-B", secondQuantity)],
    status: "active",
    updated_at: "2026-11-20T12:00:00Z",
    version,
  };
}

function controllerFor(currentDraft: DraftQuotePublic) {
  return {
    draft: currentDraft,
    draftQuery: { error: null, isPending: false },
    error: null,
    isPending: false,
    removeLine: vi.fn(),
    refreshDraft: vi.fn().mockResolvedValue({ draft: currentDraft }),
    retryLastOperation: vi.fn(),
    retryOperation: null,
    updateLine: vi.fn(),
  } as unknown as DraftQuoteController;
}

describe("QuotationDrawer", () => {
  afterEach(cleanup);

  it("keeps unrelated unsaved quantity edits while clearing acknowledged overrides", () => {
    const firstController = controllerFor(draft(3, 1, 2));
    const view = render(<QuotationDrawer controller={firstController} />);
    fireEvent.click(screen.getByRole("button", { name: /quotation/i }));

    let inputs = screen.getAllByRole("spinbutton");
    fireEvent.change(inputs[0], { target: { value: "3" } });
    fireEvent.change(inputs[1], { target: { value: "7" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Update" })[0]);
    expect(firstController.updateLine).toHaveBeenCalledWith("line-a", 3);

    const acknowledgedController = controllerFor(draft(4, 3, 2));
    view.rerender(<QuotationDrawer controller={acknowledgedController} />);
    inputs = screen.getAllByRole("spinbutton");
    expect(inputs[0]).toHaveValue(3);
    expect(inputs[1]).toHaveValue(7);

    view.rerender(<QuotationDrawer controller={controllerFor(draft(5, 3, 4))} />);
    inputs = screen.getAllByRole("spinbutton");
    expect(inputs[1]).toHaveValue(4);
  });
});
