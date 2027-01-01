"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Num } from "@/components/terminal/num";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  describeAccount,
  loadAccounts,
  type ListedAccount,
} from "@/lib/accounts/list-accounts";
import { describeCheck } from "@/lib/orders/check-messages";
import { loadMarkets, type MarketRow } from "@/lib/orders/markets";
import {
  validateOrderForm,
  type OrderFormError,
  type OrderRequestBody,
} from "@/lib/orders/order-form";
import {
  describeLegStatus,
  loadOrderStatus,
  type OrderStatusLeg,
} from "@/lib/orders/order-status";
import {
  previewOrder,
  type PreviewPlan,
} from "@/lib/orders/preview-order";
import { newRequestId, submitOrder } from "@/lib/orders/submit-order";
import {
  confirmDialogLines,
  formSignature,
  nextRequestId,
  orderReference,
  placeOrderEnabled,
  pollIntervalMs,
  shouldKeepPolling,
  shouldStopPolling,
  TICKET_ERRORS,
  type TicketForm,
} from "@/lib/orders/ticket-state";
import { createClient } from "@/lib/supabase/client";
import { cn } from "cn";

const BANNER = "TESTNET ONLY. Orders go to Hyperliquid testnet. No real money.";
const SIZE_NOTE =
  "Size is rounded down to the market step. Each account gets this USD amount.";
const PRICE_NOTE = "Price moves; the real fill can differ.";
const STOPPED = "Stopped watching. Reload to check again.";

const EMPTY_FORM: TicketForm = {
  symbol: "",
  side: "BUY",
  orderType: "MARKET",
  notional: "",
  limitPrice: "",
  accountIds: [],
};

export function OrderTicket() {
  const [form, setForm] = useState<TicketForm>(EMPTY_FORM);
  const [markets, setMarkets] = useState<MarketRow[]>([]);
  const [accounts, setAccounts] = useState<ListedAccount[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [formErrors, setFormErrors] = useState<OrderFormError[]>([]);
  const [preview, setPreview] = useState<PreviewPlan | null>(null);
  const [previewKind, setPreviewKind] = useState<"OK" | "NOT_ALLOWED" | null>(
    null,
  );
  const [previewSignature, setPreviewSignature] = useState<string | null>(null);
  const [previewBody, setPreviewBody] = useState<OrderRequestBody | null>(null);
  const [requestId, setRequestId] = useState<string | null>(null);
  const [requestSignature, setRequestSignature] = useState<string | null>(null);
  const [lastSubmitKind, setLastSubmitKind] = useState<
    "TEMPORARY" | "FAILED" | "ACCEPTED" | null
  >(null);
  const [message, setMessage] = useState<string | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [legs, setLegs] = useState<OrderStatusLeg[]>([]);
  const [watchId, setWatchId] = useState<string | null>(null);
  const [stoppedWatching, setStoppedWatching] = useState(false);
  const [nowMs] = useState(() => Date.now());
  const legsRef = useRef<OrderStatusLeg[]>([]);

  const tradable = useMemo(
    () => markets.filter((market) => market.tradable),
    [markets],
  );
  const selectableIds = useMemo(
    () =>
      accounts
        .filter(
          (account) =>
            account.account_status === "ACTIVE" &&
            account.environment === "TESTNET",
        )
        .map((account) => account.account_id),
    [accounts],
  );
  const placeEnabled = placeOrderEnabled({
    previewKind,
    previewSignature,
    form,
    submitting,
  });
  const busy = previewing || submitting;

  useEffect(() => {
    let cancelled = false;
    async function load() {
      const deps = await ticketDeps();
      const [marketResult, accountResult] = await Promise.all([
        loadMarkets(deps),
        loadAccounts(deps),
      ]);
      if (cancelled) {
        return;
      }
      if (marketResult.kind !== "OK") {
        setLoadError(ticketError(marketResult.kind));
        return;
      }
      if (accountResult.kind !== "OK") {
        setLoadError(ticketError(accountResult.kind));
        return;
      }
      const open = marketResult.markets.filter((market) => market.tradable);
      setMarkets(marketResult.markets);
      setAccounts(accountResult.accounts);
      setForm((current) => {
        if (current.symbol !== "") {
          return current;
        }
        const btc = open.find((market) => market.symbol === "BTC");
        return { ...current, symbol: btc?.symbol ?? open[0]?.symbol ?? "" };
      });
    }
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    legsRef.current = legs;
  }, [legs]);

  useEffect(() => {
    if (watchId === null) {
      return;
    }
    let cancelled = false;
    const started = Date.now();
    let timer: ReturnType<typeof setTimeout> | undefined;

    async function poll() {
      if (cancelled || watchId === null) {
        return;
      }
      const deps = await ticketDeps();
      const result = await loadOrderStatus(watchId, deps);
      if (cancelled) {
        return;
      }
      if (result.kind === "OK") {
        setLegs(result.legs);
      }
      if (result.kind === "NEEDS_RELOGIN") {
        setMessage(TICKET_ERRORS.NEEDS_RELOGIN);
      }
      const elapsedMs = Date.now() - started;
      if (
        shouldStopPolling({
          elapsedMs,
          resultKind: result.kind,
          legs: result.kind === "OK" ? result.legs : legsRef.current,
        })
      ) {
        if (
          result.kind !== "NEEDS_RELOGIN" &&
          !(result.kind === "OK" && shouldStopPolling({
            elapsedMs: 0,
            resultKind: "OK",
            legs: result.legs,
          }))
        ) {
          setStoppedWatching(true);
        }
        return;
      }
      if (shouldKeepPolling(result.kind) || result.kind === "FAILED") {
        timer = setTimeout(() => {
          void poll();
        }, pollIntervalMs());
      }
    }

    timer = setTimeout(() => {
      void poll();
    }, pollIntervalMs());
    return () => {
      cancelled = true;
      if (timer !== undefined) {
        clearTimeout(timer);
      }
    };
  }, [watchId]);

  function changeForm(patch: Partial<TicketForm>) {
    setForm((current) => ({ ...current, ...patch }));
    setPreview(null);
    setPreviewKind(null);
    setPreviewSignature(null);
    setPreviewBody(null);
    setRequestId(null);
    setRequestSignature(null);
    setLastSubmitKind(null);
    setFormErrors([]);
    setConfirmOpen(false);
  }

  function toggleAccount(accountId: string, checked: boolean) {
    const next = checked
      ? [...form.accountIds, accountId]
      : form.accountIds.filter((id) => id !== accountId);
    changeForm({ accountIds: next });
  }

  function selectAllActive() {
    changeForm({ accountIds: selectableIds });
  }

  async function onPreview() {
    const checked = validateOrderForm(form);
    if (!checked.ok) {
      setFormErrors(checked.errors);
      return;
    }
    setPreviewing(true);
    setMessage(null);
    setFormErrors([]);
    const deps = await ticketDeps();
    const result = await previewOrder(checked.body, deps);
    setPreviewing(false);
    if (result.kind === "OK" || result.kind === "NOT_ALLOWED") {
      setPreview(result.plan);
      setPreviewKind(result.kind);
      setPreviewSignature(formSignature(form));
      setPreviewBody(checked.body);
      return;
    }
    setPreview(null);
    setPreviewKind(null);
    setPreviewSignature(null);
    setPreviewBody(null);
    setMessage(ticketError(result.kind));
  }

  function openConfirm() {
    if (!placeEnabled || previewBody === null) {
      return;
    }
    setConfirmOpen(true);
  }

  async function confirmPlace() {
    if (!placeEnabled || previewBody === null || submitting) {
      return;
    }
    const signature = formSignature(form);
    const id = nextRequestId({
      previousId: requestId,
      previousSignature: requestSignature,
      form,
      lastSubmitKind,
      generate: () => newRequestId(() => crypto.randomUUID()),
    });
    setRequestId(id);
    setRequestSignature(signature);
    setSubmitting(true);
    setConfirmOpen(false);
    setMessage(null);
    setStoppedWatching(false);
    setWatchId(null);
    const deps = await ticketDeps();
    const result = await submitOrder(previewBody, id, deps);
    setSubmitting(false);
    if (result.kind === "ACCEPTED") {
      setLastSubmitKind("ACCEPTED");
      setLegs(
        result.legs.map((leg) => ({
          account_id: leg.account_id,
          label: leg.label,
          quantity: leg.quantity,
          filled_quantity: leg.filled_quantity,
          status: leg.status,
        })),
      );
      setWatchId(result.request_id);
      return;
    }
    if (result.kind === "NOT_ALLOWED") {
      setLastSubmitKind(null);
      setPreviewKind("NOT_ALLOWED");
      setMessage(null);
      setPreview((current) =>
        current === null
          ? current
          : {
              ...current,
              ok: false,
              accounts: current.accounts.map((row) => {
                const found = result.accounts.find(
                  (item) => item.account_id === row.account_id,
                );
                return found ? { ...row, checks: found.checks } : row;
              }),
            },
      );
      return;
    }
    if (result.kind === "TEMPORARY" || result.kind === "FAILED") {
      setLastSubmitKind(result.kind);
    } else {
      setLastSubmitKind(null);
    }
    setMessage(ticketError(result.kind));
  }

  const confirmLines = confirmDialogLines({
    side: form.side,
    symbol: form.symbol,
    orderType: form.orderType,
    notional: form.notional,
    accountCount: form.accountIds.length,
  });

  return (
    <div className="flex flex-col gap-2 text-[13px] text-foreground">
      <p className="rounded-[4px] border border-warning/40 bg-panel-raised px-2 py-1.5 text-[12px] font-medium text-warning">
        {BANNER}
      </p>
      {loadError ? <p role="status">{loadError}</p> : null}
      <div className="flex flex-col gap-1">
        <Label htmlFor="ticket-market">Market</Label>
        <Select
          value={form.symbol === "" ? null : form.symbol}
          onValueChange={(value) => {
            if (typeof value === "string") {
              changeForm({ symbol: value });
            }
          }}
          disabled={busy}
        >
          <SelectTrigger id="ticket-market" className="w-full">
            <SelectValue placeholder="Select market" />
          </SelectTrigger>
          <SelectContent>
            {tradable.map((market) => (
              <SelectItem key={market.symbol} value={market.symbol}>
                {market.symbol}
                {market.mid === null ? "" : ` · ${market.mid}`}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <div className="flex gap-1">
        <Button
          type="button"
          variant="outline"
          disabled={busy}
          className={cn(
            "flex-1",
            form.side === "BUY" && "border-long/40 text-long",
          )}
          onClick={() => changeForm({ side: "BUY" })}
        >
          Buy
        </Button>
        <Button
          type="button"
          variant="outline"
          disabled={busy}
          className={cn(
            "flex-1",
            form.side === "SELL" && "border-short/40 text-short",
          )}
          onClick={() => changeForm({ side: "SELL" })}
        >
          Sell
        </Button>
      </div>
      <div className="flex gap-1">
        <Button
          type="button"
          variant={form.orderType === "MARKET" ? "default" : "outline"}
          disabled={busy}
          className="flex-1"
          onClick={() => changeForm({ orderType: "MARKET", limitPrice: "" })}
        >
          Market
        </Button>
        <Button
          type="button"
          variant={form.orderType === "LIMIT" ? "default" : "outline"}
          disabled={busy}
          className="flex-1"
          onClick={() => changeForm({ orderType: "LIMIT" })}
        >
          Limit
        </Button>
      </div>
      {form.orderType === "LIMIT" ? (
        <div className="flex flex-col gap-1">
          <Label htmlFor="ticket-limit">Limit price</Label>
          <Input
            id="ticket-limit"
            inputMode="decimal"
            autoComplete="off"
            disabled={busy}
            value={form.limitPrice}
            onChange={(event) => changeForm({ limitPrice: event.target.value })}
          />
        </div>
      ) : null}
      <div className="flex flex-col gap-1">
        <Label htmlFor="ticket-notional">Amount in USD</Label>
        <Input
          id="ticket-notional"
          inputMode="decimal"
          autoComplete="off"
          disabled={busy}
          value={form.notional}
          onChange={(event) => changeForm({ notional: event.target.value })}
        />
        <p className="text-[11px] text-muted-foreground">{SIZE_NOTE}</p>
      </div>
      <div className="flex flex-col gap-1">
        <div className="flex items-center justify-between">
          <Label>Accounts</Label>
          <button
            type="button"
            className="text-[11px] text-primary underline-offset-2 hover:underline"
            disabled={busy}
            onClick={selectAllActive}
          >
            select all active
          </button>
        </div>
        <ul className="flex max-h-32 flex-col gap-1 overflow-auto">
          {accounts.map((account) => {
            const view = describeAccount(account, nowMs);
            const selectable =
              account.account_status === "ACTIVE" &&
              account.environment === "TESTNET";
            return (
              <li
                key={account.account_id}
                className={cn(
                  "flex items-center gap-2",
                  !selectable && "text-muted-foreground opacity-60",
                )}
              >
                <Checkbox
                  checked={form.accountIds.includes(account.account_id)}
                  disabled={!selectable || busy}
                  onCheckedChange={(checked) =>
                    toggleAccount(account.account_id, checked === true)
                  }
                />
                <span>
                  {view.title}
                  {selectable ? "" : ` · ${view.statusLabel}`}
                </span>
              </li>
            );
          })}
        </ul>
      </div>
      {formErrors.length > 0 ? (
        <ul className="flex flex-col gap-0.5 text-[12px] text-short">
          {formErrors.map((error) => (
            <li key={error.field}>{error.message}</li>
          ))}
        </ul>
      ) : null}
      <div className="flex gap-1">
        <Button
          type="button"
          variant="outline"
          disabled={busy}
          onClick={() => {
            void onPreview();
          }}
        >
          Preview
        </Button>
        <Button type="button" disabled={!placeEnabled || busy} onClick={openConfirm}>
          Place order
        </Button>
      </div>
      {preview ? (
        <div className="flex flex-col gap-1">
          <p className="text-[12px] text-muted-foreground">
            Reference price:{" "}
            {preview.reference_price === null ? "—" : preview.reference_price}
          </p>
          <p className="text-[11px] text-muted-foreground">{PRICE_NOTE}</p>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Account</TableHead>
                <TableHead>Qty</TableHead>
                <TableHead>USD</TableHead>
                <TableHead>Checks</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {preview.accounts.map((row) => (
                <TableRow key={row.account_id}>
                  <TableCell>{row.label ?? "Unnamed account"}</TableCell>
                  <TableCell>
                    <Num value={row.quantity} />
                  </TableCell>
                  <TableCell>
                    <Num value={row.estimated_notional} />
                  </TableCell>
                  <TableCell>
                    {row.checks.length === 0
                      ? "OK"
                      : row.checks.map((code) => describeCheck(code)).join(" ")}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      ) : null}
      {message ? <p role="status">{message}</p> : null}
      {requestId ? (
        <p className="text-[11px] text-faint">{orderReference(requestId)}</p>
      ) : null}
      {legs.length > 0 ? (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Account</TableHead>
              <TableHead>Qty</TableHead>
              <TableHead>Filled</TableHead>
              <TableHead>Status</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {legs.map((leg) => {
              const view = describeLegStatus(leg.status);
              return (
                <TableRow key={leg.account_id}>
                  <TableCell>{leg.label ?? "Unnamed account"}</TableCell>
                  <TableCell>
                    <Num value={leg.quantity} />
                  </TableCell>
                  <TableCell>
                    <Num value={leg.filled_quantity} />
                  </TableCell>
                  <TableCell className={toneClass(view.tone)}>
                    {view.label}
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      ) : null}
      {stoppedWatching ? <p role="status">{STOPPED}</p> : null}
      <Dialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <DialogContent showCloseButton={false}>
          <DialogHeader>
            <DialogTitle>Place testnet order</DialogTitle>
            <DialogDescription>
              {confirmLines.map((line) => (
                <span key={line} className="block">
                  {line}
                </span>
              ))}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={submitting}
              onClick={() => setConfirmOpen(false)}
            >
              Cancel
            </Button>
            <Button
              type="button"
              disabled={submitting}
              onClick={() => {
                void confirmPlace();
              }}
            >
              Place testnet order
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

async function ticketDeps() {
  const supabase = createClient();
  const { data } = await supabase.auth.getSession();
  const accessToken =
    typeof data.session?.access_token === "string"
      ? data.session.access_token
      : null;
  return {
    apiBaseUrl: process.env.NEXT_PUBLIC_PLURI_API_URL ?? "",
    accessToken,
    fetch,
  };
}

function ticketError(kind: string): string {
  if (kind in TICKET_ERRORS) {
    return TICKET_ERRORS[kind as keyof typeof TICKET_ERRORS];
  }
  return TICKET_ERRORS.FAILED;
}

function toneClass(tone: "neutral" | "good" | "warn" | "bad"): string {
  if (tone === "good") {
    return "text-long";
  }
  if (tone === "bad") {
    return "text-short";
  }
  if (tone === "warn") {
    return "text-warning";
  }
  return "text-muted-foreground";
}
