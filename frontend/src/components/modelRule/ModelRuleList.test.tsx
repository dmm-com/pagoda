import { act, render, screen, within } from "@testing-library/react";

import { ModelRuleList } from "./ModelRuleList";

import { TestWrapper } from "TestWrapper";
import { aironeApiClient } from "repository/AironeApiClient";
import { AttributeTypes } from "services/Constants";
import { ServerContext } from "services/ServerContext";

beforeEach(() => {
  vi.clearAllMocks();
});

describe("ModelRuleList", () => {
  test("renders rules with their attribute counts", async () => {
    vi.spyOn(ServerContext, "getInstance").mockReturnValue({
      user: { isReadonly: false },
    } as unknown as ServerContext);
    const getModelRulesMock = vi
      .spyOn(aironeApiClient, "getModelRules")
      .mockResolvedValue({
        count: 1,
        results: [
          {
            id: 1,
            name: "rule0",
            note: "for test",
            isActive: true,
            attributes: [
              {
                id: 100,
                name: "title",
                type: AttributeTypes.string.type,
                referral: [],
                defaultValue: null,
              },
            ],
          },
        ],
      });

    await act(async () => {
      render(<ModelRuleList />, { wrapper: TestWrapper });
    });

    expect(getModelRulesMock).toHaveBeenCalledWith(1);
    expect(screen.getByText("rule0")).toBeInTheDocument();
    expect(screen.getByText("for test")).toBeInTheDocument();
    const row = screen.getByText("rule0").closest("tr");
    expect(row).not.toBeNull();
    expect(within(row as HTMLElement).getByText("1")).toBeInTheDocument();
  });

  test("shows the empty message when no rule exists", async () => {
    vi.spyOn(ServerContext, "getInstance").mockReturnValue({
      user: { isReadonly: false },
    } as unknown as ServerContext);
    vi.spyOn(aironeApiClient, "getModelRules").mockResolvedValue({
      count: 0,
      results: [],
    });

    await act(async () => {
      render(<ModelRuleList />, { wrapper: TestWrapper });
    });

    expect(
      screen.getByText("モデルルールはまだありません"),
    ).toBeInTheDocument();
  });
});
