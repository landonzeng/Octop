import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, waitFor } from "@testing-library/react";
import { StrictMode } from "react";

const {
  exchangeOidcCode,
  setAuthToken,
  navigate,
  applyUserLocale,
  refreshServerLabels,
} = vi.hoisted(() => ({
  exchangeOidcCode: vi.fn(),
  setAuthToken: vi.fn(),
  navigate: vi.fn(),
  applyUserLocale: vi.fn(),
  refreshServerLabels: vi.fn(),
}));

vi.mock("react-router-dom", () => ({ useNavigate: () => navigate }));
vi.mock("../../api", () => ({
  getRememberLoginPreference: () => false,
  setAuthToken,
}));
vi.mock("../../api/modules/auth", () => ({ authApi: { exchangeOidcCode } }));
vi.mock("../../i18n", () => ({ refreshServerLabels }));
vi.mock("../../utils/locale", () => ({ applyUserLocale }));

import ExternalComplete, {
  readExternalCompleteParams,
} from "./ExternalComplete";

describe("readExternalCompleteParams", () => {
  it("reads the one-time code from the hash only", () => {
    expect(
      readExternalCompleteParams(
        "#code=from-hash&redirect=%2Fsettings",
        "?code=from-query",
      ),
    ).toEqual({ code: "from-hash", redirect: "/settings" });
  });

  it("does not accept a query code as the credential", () => {
    expect(
      readExternalCompleteParams("", "?code=legacy&redirect=%2Fchat"),
    ).toEqual({ code: null, redirect: "/chat" });
  });

  it("returns a null code when the hash does not carry one", () => {
    expect(readExternalCompleteParams("#redirect=%2Fchat", "")).toEqual({
      code: null,
      redirect: "/chat",
    });
  });

  it("still reads redirect from the query when the hash has only a code", () => {
    expect(
      readExternalCompleteParams("#code=once", "?redirect=%2Fagents"),
    ).toEqual({ code: "once", redirect: "/agents" });
  });

  it("returns redirect verbatim and leaves validation to safeRedirect", () => {
    expect(
      readExternalCompleteParams(
        "#code=t&redirect=%2F%2Fidentity.example.com",
        "",
      ),
    ).toEqual({ code: "t", redirect: "//identity.example.com" });
  });

  it("ignores access_token in the hash and the query", () => {
    expect(
      readExternalCompleteParams(
        "#access_token=jwt",
        "?access_token=jwt&redirect=%2Fchat",
      ),
    ).toEqual({ code: null, redirect: "/chat" });
  });
});

describe("ExternalComplete handoff", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    exchangeOidcCode.mockReset();
    applyUserLocale.mockResolvedValue(undefined);
    refreshServerLabels.mockResolvedValue(undefined);
    window.name = "external-window";
  });

  afterEach(() => {
    window.history.replaceState(null, "", "/");
    window.name = "";
  });

  it("clears credentials before exchanging once under StrictMode and stores the JWT", async () => {
    window.history.replaceState(
      null,
      "",
      "/login/external?redirect=%2Fagents#code=once",
    );
    exchangeOidcCode.mockImplementation(async () => {
      expect(window.location.hash).toBe("");
      expect(window.location.search).toBe("");
      return { access_token: "session-jwt", user: { locale: "zh" } };
    });

    const { container } = render(
      <StrictMode>
        <ExternalComplete />
      </StrictMode>,
    );

    expect(container).toBeEmptyDOMElement();
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith("/agents", { replace: true }),
    );
    expect(exchangeOidcCode).toHaveBeenCalledExactlyOnceWith("once");
    expect(setAuthToken).toHaveBeenCalledWith("session-jwt", false);
    expect(applyUserLocale).toHaveBeenCalledWith("zh");
    expect(refreshServerLabels).toHaveBeenCalledWith("zh");
    expect(window.location.href).not.toContain("session-jwt");
    expect(window.name).toBe("external-window");
  });

  it("rejects query credentials, clears the URL and returns to login", () => {
    window.history.replaceState(
      null,
      "",
      "/login/external?code=query#access_token=jwt",
    );
    render(<ExternalComplete />);

    expect(window.location.hash).toBe("");
    expect(window.location.search).toBe("");
    expect(exchangeOidcCode).not.toHaveBeenCalled();
    expect(setAuthToken).not.toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith("/login", { replace: true });
  });

  it("returns to login when the one-time code exchange fails", async () => {
    window.history.replaceState(null, "", "/login/external#code=expired");
    exchangeOidcCode.mockRejectedValue(new Error("expired"));
    render(<ExternalComplete />);

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith("/login", { replace: true }),
    );
    expect(setAuthToken).not.toHaveBeenCalled();
    expect(window.location.hash).toBe("");
  });

  it("falls back to chat for a redirect outside the site", async () => {
    window.history.replaceState(
      null,
      "",
      "/login/external#code=once&redirect=%2F%2Fidentity.example.com",
    );
    exchangeOidcCode.mockResolvedValue({
      access_token: "session-jwt",
      user: { locale: "en" },
    });
    render(<ExternalComplete />);

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith("/chat", { replace: true }),
    );
  });
});
