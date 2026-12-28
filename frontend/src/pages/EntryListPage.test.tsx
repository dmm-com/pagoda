/**
 */

import { act, render, screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { createMemoryRouter, RouterProvider } from "react-router";

import { EntryListPage } from "./EntryListPage";

import { TestWrapperWithoutRoutes } from "TestWrapper";
import i18n from "i18n/config";
import { entityEntriesPath } from "routes/Routes";
import { ACLType } from "services/ACLUtil";
import { EntityStatus } from "services/Constants";

const server = setupServer(
  // getEntity
  http.get("http://localhost/entity/api/v2/1", () => {
    return HttpResponse.json({
      id: 1,
      name: "aaa",
      note: "",
      is_toplevel: false,
      attrs: [],
      webhooks: [],
      isolation_rules: [],
      delete_chain_exclude_entities: [],
      permission: ACLType.Full,
    });
  }),
  // getEntries
  http.get("http://localhost/entity/api/v2/1/entries/", () => {
    return HttpResponse.json({
      count: 2,
      next: null,
      previous: null,
      results: [
        {
          id: 1,
          name: "aaa",
          schema: { id: 1, name: "aaa", permission: ACLType.Full },
          is_active: true,
          aliases: [],
          permission: ACLType.Full,
        },
        {
          id: 2,
          name: "aaaaa",
          schema: { id: 1, name: "aaa", permission: ACLType.Full },
          is_active: true,
          aliases: [],
          permission: ACLType.Full,
        },
        {
          id: 3,
          name: "bbbbb",
          schema: { id: 1, name: "aaa", permission: ACLType.Full },
          is_active: true,
          aliases: [],
          permission: ACLType.Full,
        },
      ],
    });
  }),
);

beforeAll(() => server.listen());
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

describe("EntryListPage", () => {
  test("should match snapshot", async () => {
    const router = createMemoryRouter(
      [
        {
          path: entityEntriesPath(":entityId"),
          element: <EntryListPage />,
        },
      ],
      {
        initialEntries: ["/ui/entities/1/entries"],
      },
    );
    const result = await act(async () => {
      return render(<RouterProvider router={router} />, {
        wrapper: TestWrapperWithoutRoutes,
      });
    });
    await waitFor(() => {
      expect(screen.queryByTestId("loading")).not.toBeInTheDocument();
    });

    expect(result).toMatchSnapshot();
  });

  test("renders in English", async () => {
    await act(async () => {
      await i18n.changeLanguage("en");
    });

    const router = createMemoryRouter(
      [
        {
          path: entityEntriesPath(":entityId"),
          element: <EntryListPage />,
        },
      ],
      {
        initialEntries: ["/ui/entities/1/entries"],
      },
    );
    await act(async () => {
      render(<RouterProvider router={router} />, {
        wrapper: TestWrapperWithoutRoutes,
      });
    });
    await waitFor(() => {
      expect(screen.queryByTestId("loading")).not.toBeInTheDocument();
    });

    expect(screen.getByText("Entry list")).toBeInTheDocument();
    expect(screen.getByText("Create new entry")).toBeInTheDocument();
  });

  test("shows a notice when the entity breaches ModelRule", async () => {
    server.use(
      http.get("http://localhost/entity/api/v2/1", () => {
        return HttpResponse.json({
          id: 1,
          name: "aaa",
          note: "",
          is_toplevel: false,
          attrs: [],
          webhooks: [],
          isolation_rules: [],
          delete_chain_exclude_entities: [],
          permission: ACLType.Full,
          status: EntityStatus.BREACH_OF_MODELRULE,
        });
      }),
    );

    const router = createMemoryRouter(
      [
        {
          path: entityEntriesPath(":entityId"),
          element: <EntryListPage />,
        },
      ],
      {
        initialEntries: ["/ui/entities/1/entries"],
      },
    );
    await act(async () => {
      render(<RouterProvider router={router} />, {
        wrapper: TestWrapperWithoutRoutes,
      });
    });
    await waitFor(() => {
      expect(screen.queryByTestId("loading")).not.toBeInTheDocument();
    });

    expect(
      screen.getByText("このモデルは制約に違反しています"),
    ).toBeInTheDocument();
  });
});
