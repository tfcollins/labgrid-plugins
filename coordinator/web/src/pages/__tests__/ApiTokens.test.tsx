import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import ApiTokens from "../ApiTokens";

vi.mock("../../api/auth", () => ({
  authApi: {
    listTokens: vi.fn().mockResolvedValue([
      { id: 1, name: "ci-bot", prefix: "lgp_abc123", created_at: 1700000000, expires_at: null, last_used_at: null },
    ]),
    createToken: vi.fn().mockResolvedValue({
      id: 2, name: "agent", prefix: "lgp_xyz789", created_at: 1700000000,
      expires_at: 1707776000, last_used_at: null, token: "lgp_xyz789-secret-plaintext",
    }),
    revokeToken: vi.fn().mockResolvedValue(undefined),
  },
}));

const wrap = (ui: React.ReactNode) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return (
    <ChakraProvider>
      <QueryClientProvider client={qc}>
        <MemoryRouter>{ui}</MemoryRouter>
      </QueryClientProvider>
    </ChakraProvider>
  );
};

describe("ApiTokens", () => {
  beforeEach(() => vi.clearAllMocks());

  it("lists tokens by name and prefix", async () => {
    render(wrap(<ApiTokens />));
    expect(await screen.findByText("ci-bot")).toBeInTheDocument();
    expect(screen.getByText("lgp_abc123…")).toBeInTheDocument();
  });

  it("creates a token and shows the plaintext once", async () => {
    const { authApi } = await import("../../api/auth");
    render(wrap(<ApiTokens />));
    await screen.findByText("ci-bot");
    fireEvent.click(screen.getByRole("button", { name: /new token/i }));
    fireEvent.change(screen.getByLabelText(/name/i), { target: { value: "agent" } });
    fireEvent.click(screen.getByRole("button", { name: /^create$/i }));
    await waitFor(() => expect(authApi.createToken).toHaveBeenCalledWith("agent", 90));
    expect(await screen.findByTestId("new-token")).toHaveTextContent(
      "lgp_xyz789-secret-plaintext",
    );
  });

  it("revokes a token", async () => {
    const { authApi } = await import("../../api/auth");
    render(wrap(<ApiTokens />));
    await screen.findByText("ci-bot");
    fireEvent.click(screen.getByRole("button", { name: /^revoke$/i }));
    fireEvent.click(await screen.findByRole("button", { name: /confirm revoke/i }));
    await waitFor(() => expect(authApi.revokeToken).toHaveBeenCalledWith(1));
  });
});
