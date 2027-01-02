import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";

import { STORAGE_ACCESS_REACTIVATION_KEY } from "../services/iframeStorageAccess";

import { IframeRouteBoundary } from "./IframeRouteBoundary";

describe("IframeRouteBoundary", () => {
  afterEach(() => {
    sessionStorage.clear();
  });

  test("clears the reactivation marker after an iframe route loads", async () => {
    sessionStorage.setItem(STORAGE_ACCESS_REACTIVATION_KEY, String(Date.now()));

    render(
      <MemoryRouter initialEntries={["/ui/iframe/systemview/"]}>
        <Routes>
          <Route path="/ui/iframe/*" element={<IframeRouteBoundary />}>
            <Route path="systemview/" element={<div>SystemView loaded</div>} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(screen.getByText("SystemView loaded")).toBeInTheDocument();
    await waitFor(() =>
      expect(
        sessionStorage.getItem(STORAGE_ACCESS_REACTIVATION_KEY),
      ).toBeNull(),
    );
  });
});
