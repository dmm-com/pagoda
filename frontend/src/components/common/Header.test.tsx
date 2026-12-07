/**
 */

import {
  act,
  render,
  screen,
  fireEvent,
  waitFor,
  within,
} from "@testing-library/react";

import { Header } from "./Header";

import { TestWrapper } from "TestWrapper";
import { useInterval } from "hooks/useInterval";
import { aironeApiClient } from "repository/AironeApiClient";
import { JobOperations, JobStatuses } from "services/Constants";
import { setCustomJobOperations } from "services/JobUtil";

// Mock ServerContext - configurable per test
const defaultServerContext = {
  title: "Airone",
  version: "1.0.0",
  headerColor: "#1976d2",
  legacyUiDisabled: true,
  extendedHeaderMenus: [] as Array<{
    name: string;
    children: Array<{ name: string; url: string }>;
  }>,
  user: { id: 1, username: "testuser" },
};

let mockServerContext = { ...defaultServerContext };

vi.mock("../../services/ServerContext", () => ({
  ServerContext: {
    getInstance: () => mockServerContext,
  },
}));

// Mock useTranslation
vi.mock("../../hooks/useTranslation", () => ({
  useTranslation: () => ({
    t: (key: string) => {
      const translations: Record<string, string> = {
        categories: "Categories",
        entities: "Entities",
        advancedSearch: "Advanced Search",
        management: "Management",
        manageUsers: "Users",
        manageGroups: "Groups",
        manageRoles: "Roles",
        manageTriggers: "Triggers",
        previousVersion: "Previous Version",
        currentUser: "(current user)",
        userSetting: "User Settings",
        logout: "Logout",
        noRunningJobs: "No running jobs",
        jobs: "Jobs",
        "header.openNavigationMenu": "Open navigation menu",
      };
      return translations[key] || key;
    },
    i18n: { language: "en" },
    ready: true,
  }),
}));

// Mock useSimpleSearch
const { mockSubmitQuery } = vi.hoisted(() => ({ mockSubmitQuery: vi.fn() }));
vi.mock("../../hooks/useSimpleSearch", () => ({
  useSimpleSearch: () => [undefined, 1, mockSubmitQuery, vi.fn()],
}));

// Mock aironeApiClient
vi.mock("../../repository/AironeApiClient", () => ({
  aironeApiClient: {
    getRecentJobs: vi.fn().mockResolvedValue([]),
  },
}));

// Mock useInterval
vi.mock("../../hooks/useInterval", () => ({
  useInterval: vi.fn(),
}));

describe("Header", () => {
  beforeEach(() => {
    mockServerContext = { ...defaultServerContext, extendedHeaderMenus: [] };
    mockSubmitQuery.mockClear();
  });

  afterEach(() => setCustomJobOperations([]));

  describe("rendering", () => {
    test("should render header with title", () => {
      render(<Header />, { wrapper: TestWrapper });

      expect(screen.getByText("Airone")).toBeInTheDocument();
    });

    test("should render version", () => {
      render(<Header />, { wrapper: TestWrapper });

      expect(screen.getByText("1.0.0")).toBeInTheDocument();
    });

    test("should render navigation buttons", () => {
      render(<Header />, { wrapper: TestWrapper });

      expect(screen.getByText("Categories")).toBeInTheDocument();
      expect(screen.getByText("Entities")).toBeInTheDocument();
      expect(screen.getByText("Advanced Search")).toBeInTheDocument();
      expect(screen.getByText("Management")).toBeInTheDocument();
    });

    test("should render search box", () => {
      render(<Header />, { wrapper: TestWrapper });

      expect(screen.getByPlaceholderText("Search")).toBeInTheDocument();
    });

    test("should render an optional header addon", () => {
      render(<Header headerAddon={<span>Help addon</span>} />, {
        wrapper: TestWrapper,
      });

      expect(screen.getByText("Help addon")).toBeInTheDocument();
    });
  });

  describe("user menu", () => {
    test("should show user menu when user icon is clicked", async () => {
      render(<Header />, { wrapper: TestWrapper });

      // Find the user icon button (PersonIcon)
      const buttons = screen.getAllByRole("button");
      const userButton = buttons.find((btn) =>
        btn.querySelector('svg[data-testid="PersonIcon"]'),
      );

      if (userButton) {
        fireEvent.click(userButton);

        await waitFor(() => {
          expect(screen.getByText(/testuser/)).toBeInTheDocument();
        });
      }
    });
  });

  describe("job menu", () => {
    test("links only completed built-in and registered custom exports", async () => {
      setCustomJobOperations([
        { operation: 9001, label: "Custom export", downloadable: true },
        { operation: 9002, label: "Private", downloadable: false },
      ]);
      vi.mocked(aironeApiClient.getRecentJobs).mockResolvedValueOnce([
        {
          id: 1,
          operation: 9001,
          status: JobStatuses.DONE,
          text: "custom.csv",
          target: {
            id: 1,
            name: "custom.csv",
            schemaId: null,
            schemaName: null,
          },
          user: "test",
          createdAt: new Date(),
          passedTime: 0,
        },
        {
          id: 2,
          operation: 9001,
          status: JobStatuses.PROCESSING,
          text: "pending.csv",
          target: {
            id: 2,
            name: "pending.csv",
            schemaId: null,
            schemaName: null,
          },
          user: "test",
          createdAt: new Date(),
          passedTime: 0,
        },
        {
          id: 3,
          operation: 9002,
          status: JobStatuses.DONE,
          text: "private.csv",
          target: {
            id: 3,
            name: "private.csv",
            schemaId: null,
            schemaName: null,
          },
          user: "test",
          createdAt: new Date(),
          passedTime: 0,
        },
        {
          id: 4,
          operation: JobOperations.EXPORT_ENTRY,
          status: JobStatuses.DONE,
          text: "existing.csv",
          target: {
            id: 4,
            name: "existing.csv",
            schemaId: null,
            schemaName: null,
          },
          user: "test",
          createdAt: new Date(),
          passedTime: 0,
        },
      ]);
      render(<Header />, { wrapper: TestWrapper });
      const refresh = vi.mocked(useInterval).mock.calls.at(-1)?.[0];
      expect(refresh).toBeDefined();
      await act(async () => {
        await refresh?.();
      });
      const button = screen
        .getAllByRole("button")
        .find((item) => item.querySelector('svg[data-testid="TaskIcon"]'));
      expect(button).toBeDefined();
      fireEvent.click(button!);
      expect(screen.getByRole("link", { name: /custom.csv/ })).toHaveAttribute(
        "href",
        "/job/api/v2/1/download?encode=utf-8",
      );
      expect(
        screen.getByRole("link", { name: /existing.csv/ }),
      ).toHaveAttribute("href", "/job/api/v2/4/download?encode=utf-8");
      expect(
        screen.queryByRole("link", { name: /pending.csv|private.csv/ }),
      ).not.toBeInTheDocument();
    });

    test("should show job menu when job icon is clicked", async () => {
      render(<Header />, { wrapper: TestWrapper });

      const buttons = screen.getAllByRole("button");
      const jobButton = buttons.find((btn) =>
        btn.querySelector('svg[data-testid="TaskIcon"]'),
      );

      if (jobButton) {
        fireEvent.click(jobButton);

        await waitFor(() => {
          expect(screen.getByText("No running jobs")).toBeInTheDocument();
        });
      }
    });
  });

  describe("management menu", () => {
    test("should show management submenu on hover", async () => {
      render(<Header />, { wrapper: TestWrapper });

      const managementButton = screen.getByText("Management");
      fireEvent.mouseEnter(managementButton);

      await waitFor(() => {
        expect(screen.getByText("Users")).toBeInTheDocument();
        expect(screen.getByText("Groups")).toBeInTheDocument();
        expect(screen.getByText("Roles")).toBeInTheDocument();
        expect(screen.getByText("Triggers")).toBeInTheDocument();
      });
    });

    test("should close management submenu on mouse leave", async () => {
      render(<Header />, { wrapper: TestWrapper });

      const managementButton = screen.getByText("Management");
      fireEvent.mouseEnter(managementButton);

      await waitFor(() => {
        expect(screen.getByText("Users")).toBeInTheDocument();
      });

      // Find the menu list and trigger mouseLeave
      const menuItems = screen.getByText("Users").closest("ul");
      if (menuItems) {
        fireEvent.mouseLeave(menuItems);
      }

      await waitFor(() => {
        expect(screen.queryByText("Users")).not.toBeVisible();
      });
    });
  });

  describe("extended header menus", () => {
    test("should open the import modal from the management menu", async () => {
      render(<Header />, { wrapper: TestWrapper });

      fireEvent.mouseEnter(screen.getByText("Management"));
      fireEvent.click(await screen.findByText("importData"));

      expect(await screen.findByText("commonImport.title")).toBeInTheDocument();
    });

    test("should show extended menu items on hover", async () => {
      mockServerContext = {
        ...defaultServerContext,
        extendedHeaderMenus: [
          {
            name: "External Tools",
            children: [
              { name: "Tool A", url: "https://tool-a.example.com" },
              { name: "Tool B", url: "https://tool-b.example.com" },
            ],
          },
        ],
      };

      render(<Header />, { wrapper: TestWrapper });

      const extendedMenuButton = screen.getByText("External Tools");
      expect(extendedMenuButton).toBeInTheDocument();

      fireEvent.mouseEnter(extendedMenuButton);

      await waitFor(() => {
        expect(screen.getByText("Tool A")).toBeInTheDocument();
        expect(screen.getByText("Tool B")).toBeInTheDocument();
      });
    });

    test("should close extended menu on mouse leave", async () => {
      mockServerContext = {
        ...defaultServerContext,
        extendedHeaderMenus: [
          {
            name: "External Tools",
            children: [{ name: "Tool A", url: "https://tool-a.example.com" }],
          },
        ],
      };

      render(<Header />, { wrapper: TestWrapper });

      const extendedMenuButton = screen.getByText("External Tools");
      fireEvent.mouseEnter(extendedMenuButton);

      await waitFor(() => {
        expect(screen.getByText("Tool A")).toBeInTheDocument();
      });

      const menuItems = screen.getByText("Tool A").closest("ul");
      if (menuItems) {
        fireEvent.mouseLeave(menuItems);
      }

      await waitFor(() => {
        expect(screen.queryByText("Tool A")).not.toBeVisible();
      });
    });

    test("should render links with correct href in extended menu", async () => {
      mockServerContext = {
        ...defaultServerContext,
        extendedHeaderMenus: [
          {
            name: "External Tools",
            children: [{ name: "Tool A", url: "https://tool-a.example.com" }],
          },
        ],
      };

      render(<Header />, { wrapper: TestWrapper });

      fireEvent.mouseEnter(screen.getByText("External Tools"));

      await waitFor(() => {
        const toolLink = screen.getByText("Tool A");
        expect(toolLink.closest("a")).toHaveAttribute(
          "href",
          "https://tool-a.example.com",
        );
      });
    });
  });

  describe("search functionality", () => {
    test("should allow typing in search input", () => {
      render(<Header />, { wrapper: TestWrapper });

      const searchInput = screen.getByPlaceholderText("Search");
      fireEvent.change(searchInput, { target: { value: "test query" } });

      expect(searchInput).toHaveValue("test query");
    });
  });

  describe("navigation links", () => {
    test("should have link to categories", () => {
      render(<Header />, { wrapper: TestWrapper });

      const categoriesLink = screen.getByText("Categories");
      expect(categoriesLink.closest("a")).toHaveAttribute("href");
      expect(categoriesLink.closest("a")?.getAttribute("href")).toContain(
        "categories",
      );
    });

    test("should have link to entities", () => {
      render(<Header />, { wrapper: TestWrapper });

      const entitiesLink = screen.getByText("Entities");
      expect(entitiesLink.closest("a")).toHaveAttribute("href");
      expect(entitiesLink.closest("a")?.getAttribute("href")).toContain(
        "entities",
      );
    });

    test("should have link to advanced search", () => {
      render(<Header />, { wrapper: TestWrapper });

      const advancedSearchLink = screen.getByText("Advanced Search");
      expect(advancedSearchLink.closest("a")).toHaveAttribute("href");
      expect(advancedSearchLink.closest("a")?.getAttribute("href")).toContain(
        "advanced_search",
      );
    });
  });

  // The drawer replaces the inline navigation on narrow screens. Which of the
  // two is shown is decided by CSS media queries, which jsdom does not apply,
  // so these tests only cover the drawer's own behavior.
  describe("navigation drawer", () => {
    const openDrawer = async () => {
      fireEvent.click(
        screen.getByRole("button", { name: "Open navigation menu" }),
      );
      return await screen.findByRole("navigation");
    };

    test("should not render the drawer until it is opened", () => {
      render(<Header />, { wrapper: TestWrapper });

      expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Open navigation menu" }),
      ).toHaveAttribute("aria-expanded", "false");
    });

    test("should offer every header destination", async () => {
      mockServerContext = {
        ...defaultServerContext,
        legacyUiDisabled: false,
        extendedHeaderMenus: [
          {
            name: "External Tools",
            children: [{ name: "Tool A", url: "https://tool-a.example.com" }],
          },
        ],
      };
      render(<Header />, { wrapper: TestWrapper });

      const drawer = within(await openDrawer());
      for (const [name, href] of [
        ["Categories", "categories"],
        ["Entities", "entities"],
        ["Advanced Search", "advanced_search"],
        ["Users", "users"],
        ["Groups", "groups"],
        ["Roles", "roles"],
        ["Triggers", "triggers"],
        ["Tool A", "https://tool-a.example.com"],
        ["Previous Version", "/dashboard/"],
      ]) {
        expect(drawer.getByRole("link", { name })).toHaveAttribute(
          "href",
          expect.stringContaining(href),
        );
      }
      expect(drawer.getByText("Management")).toBeInTheDocument();
      expect(drawer.getByText("External Tools")).toBeInTheDocument();
    });

    test("should close after choosing a destination", async () => {
      render(<Header />, { wrapper: TestWrapper });

      const drawer = within(await openDrawer());
      fireEvent.click(drawer.getByRole("link", { name: "Entities" }));

      await waitFor(() => {
        expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
      });
    });

    test("should open the import modal and close the drawer", async () => {
      render(<Header />, { wrapper: TestWrapper });

      const drawer = within(await openDrawer());
      fireEvent.click(drawer.getByText("importData"));

      expect(await screen.findByText("commonImport.title")).toBeInTheDocument();
      await waitFor(() => {
        expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
      });
    });

    test("should submit a search and close", async () => {
      render(<Header />, { wrapper: TestWrapper });

      const drawer = within(await openDrawer());
      const input = drawer.getByPlaceholderText("Search");
      fireEvent.change(input, { target: { value: "web" } });
      fireEvent.keyDown(input, { key: "Enter" });

      expect(mockSubmitQuery).toHaveBeenCalledWith("web");
      await waitFor(() => {
        expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
      });
    });
  });
});
