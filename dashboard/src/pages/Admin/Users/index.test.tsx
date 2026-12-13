import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import type { Dispatch, SetStateAction } from "react";
import type { OctopUser } from "../../../api/modules/auth";
import { CurrentUserProvider } from "../../../hooks/useCurrentUser";

const { getOauthProvider, putOauthProvider, testOauthProvider, t } = vi.hoisted(
  () => ({
    getOauthProvider: vi.fn(),
    putOauthProvider: vi.fn(),
    testOauthProvider: vi.fn(),
    t: (key: string) => key,
  }),
);

// 与 LDAP 表单测试一致：翻译函数保持引用稳定，避免 effect 重载配置覆盖输入。
vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t,
    i18n: { language: "zh", changeLanguage: () => Promise.resolve() },
  }),
}));

vi.mock("../../../api/modules/sso", () => ({
  ssoApi: {
    getOauthProvider,
    putOauthProvider,
    testOauthProvider,
    getOidcConfig: vi.fn(),
    putOidcConfig: vi.fn(),
    testOidcConfig: vi.fn(),
    getFeishuConfig: vi.fn(),
    putFeishuConfig: vi.fn(),
    testFeishuConfig: vi.fn(),
  },
}));

vi.mock("@/utils/antdMessage", () => ({
  message: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

vi.mock("../../../context/AgentContext", () => ({
  useAgent: () => ({ activeAgent: null }),
}));

vi.mock("../../../hooks/useIsMobile", () => ({
  useIsMobile: () => false,
}));

vi.mock("./UsersListPanel", () => ({
  default: () => <div>users-list</div>,
}));

import AdminUsersPage from "./index";

/** 测试用管理员：绕过页签权限，保留 main 的分组与 LDAP 页签。 */
const adminUser: OctopUser = {
  id: 1,
  username: "admin",
  role: "admin",
  display_name: "Admin",
  locale: "zh",
};

/** 未启用的空外部系统配置。 */
const emptyOauth = {
  kind: "external",
  enabled: false,
  display_name: "",
  client_id: "",
  has_client_secret: false,
  extra: {},
};

/** 在指定地址挂载用户管理页，沿用现有管理员上下文。 */
function renderUsers(path: string, user: OctopUser = adminUser) {
  const setUser = vi.fn() as Dispatch<SetStateAction<OctopUser | null>>;
  return render(
    <MemoryRouter initialEntries={[path]}>
      <CurrentUserProvider user={user} setUser={setUser}>
        <AdminUsersPage />
      </CurrentUserProvider>
    </MemoryRouter>,
  );
}

describe("AdminUsersPage external tab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getOauthProvider.mockResolvedValue(emptyOauth);
  });

  it("shows every users tab and the external panel from ?tab=external", async () => {
    renderUsers("/admin/users?tab=external");

    expect(screen.getAllByRole("tab")).toHaveLength(9);
    expect(
      screen.getByRole("tab", { name: /外部系统登录|adminUsers.tabExternal/ }),
    ).toHaveAttribute("aria-selected", "true");

    await waitFor(() => {
      expect(
        screen.getByRole("heading", {
          name: /adminSso.externalTitle|外部系统登录/,
        }),
      ).toBeInTheDocument();
    });
    await waitFor(() => {
      expect(
        screen.getByText(
          /adminSso.externalExchangeTitle|POST \/api\/auth\/external\/exchange/,
        ),
      ).toBeInTheDocument();
    });
    await waitFor(() =>
      expect(getOauthProvider).toHaveBeenCalledWith("external"),
    );
    expect(screen.queryByText("adminSso.loginPreview")).not.toBeInTheDocument();
    expect(screen.queryByText("adminSso.redirectUri")).not.toBeInTheDocument();
    expect(screen.getByText("adminSso.externalGuideStep4")).toBeInTheDocument();
  });

  it("keeps the external tab visible on the default users URL", () => {
    renderUsers("/admin/users");

    expect(screen.getAllByRole("tab")).toHaveLength(9);
    expect(
      screen.getByRole("tab", { name: /外部系统登录|adminUsers.tabExternal/ }),
    ).toBeInTheDocument();
  });

  it("allows an operator with only sso_external to configure external login", async () => {
    renderUsers("/admin/users?tab=external", {
      ...adminUser,
      role: "user",
      permissions: ["sso_external"],
    });

    expect(screen.getAllByRole("tab")).toHaveLength(1);
    await waitFor(() =>
      expect(getOauthProvider).toHaveBeenCalledWith("external"),
    );
  });

  it("validates the external shared secret and keeps an existing secret when blank", async () => {
    const user = userEvent.setup();
    getOauthProvider.mockResolvedValue({
      ...emptyOauth,
      display_name: "External",
      client_id: "app",
      has_client_secret: true,
    });
    putOauthProvider.mockResolvedValue({
      ...emptyOauth,
      display_name: "External",
      client_id: "app",
      has_client_secret: true,
    });
    renderUsers("/admin/users?tab=external");
    await screen.findByDisplayValue("app");

    const secret = screen.getByLabelText(/adminSso.externalSecret/);
    fireEvent.change(secret, { target: { value: "short" } });
    await user.click(screen.getByRole("button", { name: "adminSso.save" }));
    await screen.findByText("adminSso.externalSecretMin");
    expect(putOauthProvider).not.toHaveBeenCalled();

    fireEvent.change(secret, { target: { value: "   " } });
    await user.click(screen.getByRole("button", { name: "adminSso.save" }));
    await waitFor(() =>
      expect(putOauthProvider).toHaveBeenCalledWith("external", {
        enabled: false,
        display_name: "External",
        client_id: "app",
        client_secret: undefined,
      }),
    );
  });

  it("does not load external credentials without sso_external", () => {
    renderUsers("/admin/users?tab=external", {
      ...adminUser,
      role: "user",
      permissions: ["users"],
    });

    expect(
      screen.queryByRole("tab", { name: /adminUsers.tabExternal/ }),
    ).not.toBeInTheDocument();
    expect(getOauthProvider).not.toHaveBeenCalled();
  });
});
