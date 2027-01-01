"use client";

import { useEffect, useState } from "react";
import { ConnectAccountForm } from "@/components/accounts/connect-account-form";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  disconnectAccount,
  disconnectMessage,
} from "@/lib/accounts/disconnect-account";
import {
  describeAccount,
  loadAccounts,
  type ListedAccount,
  type ListAccountsResult,
} from "@/lib/accounts/list-accounts";
import { createClient } from "@/lib/supabase/client";

const ERROR_SENTENCES = {
  NEEDS_RELOGIN: "A fresh login with the second authenticator is needed.",
  MISCONFIGURED: "The API address is not set up.",
  TEMPORARY: "The account list could not be loaded. Please try again.",
  FAILED: "The account list could not be loaded.",
} as const;

const DISCONNECT_CONFIRM =
  "Disconnect this account? Pluri will delete its copy of the agent key and stop using this account. This does not remove the agent key on Hyperliquid. To finish, remove the agent (API wallet) on the Hyperliquid site too.";

export function AccountsPanel() {
  const [loading, setLoading] = useState(true);
  const [accounts, setAccounts] = useState<ListedAccount[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const [nowMs, setNowMs] = useState(0);
  const [justConnected, setJustConnected] = useState(false);
  const [disconnectTarget, setDisconnectTarget] = useState<string | null>(null);
  const [disconnecting, setDisconnecting] = useState(false);
  const [disconnectStatus, setDisconnectStatus] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;

    async function load() {
      setLoading(true);
      setError(null);
      const supabase = createClient();
      const { data } = await supabase.auth.getSession();
      const accessToken =
        typeof data.session?.access_token === "string"
          ? data.session.access_token
          : null;
      const result = await loadAccounts({
        apiBaseUrl: process.env.NEXT_PUBLIC_PLURI_API_URL ?? "",
        accessToken,
        fetch,
      });
      if (cancelled) {
        return;
      }
      applyResult(result, setAccounts, setError);
      if (result.kind === "OK" && !hasConnectingAccount(result.accounts)) {
        setJustConnected(false);
      }
      setNowMs(Date.now());
      setLoading(false);
    }

    void load();
    return () => {
      cancelled = true;
    };
  }, [reloadToken]);

  function reload() {
    setReloadToken((current) => current + 1);
  }

  function onConnected() {
    setJustConnected(true);
    reload();
  }

  function openDisconnect(accountId: string) {
    if (disconnecting) {
      return;
    }
    setDisconnectTarget(accountId);
  }

  async function confirmDisconnect() {
    if (disconnectTarget === null || disconnecting) {
      return;
    }
    const accountId = disconnectTarget;
    setDisconnecting(true);
    setDisconnectTarget(null);
    const supabase = createClient();
    const { data } = await supabase.auth.getSession();
    const accessToken =
      typeof data.session?.access_token === "string"
        ? data.session.access_token
        : null;
    const result = await disconnectAccount(
      {
        apiBaseUrl: process.env.NEXT_PUBLIC_PLURI_API_URL ?? "",
        accessToken,
        fetch,
      },
      accountId,
    );
    setDisconnectStatus(disconnectMessage(result));
    setDisconnecting(false);
    if (result.kind === "DISCONNECTED" || result.kind === "NOT_FOUND") {
      reload();
    }
  }

  return (
    <div className="flex w-full flex-col items-start gap-3">
      <div className="flex items-center gap-2">
        <Button type="button" variant="outline" onClick={reload} disabled={loading}>
          Refresh
        </Button>
      </div>
      {loading ? <p>Loading accounts...</p> : null}
      {!loading && error ? <p role="status">{error}</p> : null}
      {disconnectStatus ? <p role="status">{disconnectStatus}</p> : null}
      {!loading && !error && accounts.length === 0 ? (
        <p>No exchange accounts connected yet.</p>
      ) : null}
      {!loading && !error && accounts.length > 0 ? (
        <AccountsTable
          accounts={accounts}
          nowMs={nowMs}
          disconnecting={disconnecting}
          onDisconnect={openDisconnect}
        />
      ) : null}
      <Dialog
        open={disconnectTarget !== null}
        onOpenChange={(open) => {
          if (!open && !disconnecting) {
            setDisconnectTarget(null);
          }
        }}
      >
        <DialogContent showCloseButton={false}>
          <DialogHeader>
            <DialogTitle>Disconnect account</DialogTitle>
            <DialogDescription>{DISCONNECT_CONFIRM}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={disconnecting}
              onClick={() => setDisconnectTarget(null)}
            >
              Cancel
            </Button>
            <Button
              type="button"
              variant="destructive"
              disabled={disconnecting}
              onClick={() => {
                void confirmDisconnect();
              }}
            >
              Disconnect
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <ConnectAccountForm
        onConnected={onConnected}
        showConnectSuccess={justConnected}
      />
    </div>
  );
}

function hasConnectingAccount(accounts: ListedAccount[]): boolean {
  return accounts.some((account) => account.account_status === "CONNECTING");
}

function applyResult(
  result: ListAccountsResult,
  setAccounts: (accounts: ListedAccount[]) => void,
  setError: (error: string | null) => void,
) {
  if (result.kind === "OK") {
    setAccounts(result.accounts);
    setError(null);
    return;
  }
  setAccounts([]);
  setError(ERROR_SENTENCES[result.kind]);
}

function AccountsTable({
  accounts,
  nowMs,
  disconnecting,
  onDisconnect,
}: {
  accounts: ListedAccount[];
  nowMs: number;
  disconnecting: boolean;
  onDisconnect: (accountId: string) => void;
}) {
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>Account</TableHead>
          <TableHead>Exchange</TableHead>
          <TableHead>Network</TableHead>
          <TableHead>Status</TableHead>
          <TableHead>Agent key</TableHead>
          <TableHead>Disconnect</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {accounts.map((account) => {
          const view = describeAccount(account, nowMs);
          return (
            <TableRow key={account.account_id}>
              <TableCell>
                {account.fingerprint
                  ? `${view.title} · Key fingerprint: ${account.fingerprint.slice(0, 8)}`
                  : view.title}
              </TableCell>
              <TableCell>{view.exchangeLabel}</TableCell>
              <TableCell>{view.networkLabel}</TableCell>
              <TableCell>{view.statusLabel}</TableCell>
              <TableCell>{view.expiryLabel ?? ""}</TableCell>
              <TableCell>
                <Button
                  type="button"
                  variant="outline"
                  disabled={disconnecting}
                  onClick={() => onDisconnect(account.account_id)}
                >
                  Disconnect
                </Button>
              </TableCell>
            </TableRow>
          );
        })}
      </TableBody>
    </Table>
  );
}
