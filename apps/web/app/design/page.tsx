// Development-only preview. Remove or protect this route before launch.

import { Num } from "@/components/terminal/num";
import { Panel } from "@/components/terminal/panel";
import { Pnl } from "@/components/terminal/pnl";
import { SideBadge } from "@/components/terminal/side-badge";
import { StatusDot } from "@/components/terminal/status-dot";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import {
  Table,
  TableBody,
  TableCaption,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";

const tokens = [
  ["background", "#0a0b0d", "bg-background"],
  ["panel", "#111317", "bg-panel"],
  ["panel-raised", "#171a20", "bg-panel-raised"],
  ["border", "#1f2430", "bg-border"],
  ["border-strong", "#2b3140", "bg-border-strong"],
  ["text", "#e6e8eb", "bg-foreground"],
  ["text-muted", "#8b919c", "bg-muted-foreground"],
  ["text-faint", "#5c6370", "bg-faint"],
  ["accent", "#50d2c1", "bg-accent"],
  ["long", "#2ebd85", "bg-long"],
  ["short", "#f6465d", "bg-short"],
  ["warning", "#f0b90b", "bg-warning"],
  ["info", "#4c8dff", "bg-info"],
] as const;

const sampleRows = [
  {
    pair: "FAKE-AAA",
    side: "long",
    size: "1.2500",
    entry: "100.00",
    mark: "110.00",
    pnl: "+10.00",
  },
  {
    pair: "FAKE-BBB",
    side: "short",
    size: "2.0000",
    entry: "50.00",
    mark: "48.00",
    pnl: "-4.00",
  },
  {
    pair: "FAKE-CCC",
    side: "long",
    size: "0.5000",
    entry: "20.00",
    mark: "20.00",
    pnl: "0.00",
  },
  {
    pair: "FAKE-DDD",
    side: "short",
    size: "10.0000",
    entry: "3.50",
    mark: "3.75",
    pnl: "+2.50",
  },
  {
    pair: "FAKE-EEE",
    side: "long",
    size: "0.0100",
    entry: "1000.00",
    mark: "990.00",
    pnl: "-0.10",
  },
  {
    pair: "FAKE-FFF",
    side: "short",
    size: "4.0000",
    entry: "8.00",
    mark: "8.25",
    pnl: "+1.00",
  },
] as const;

export default function DesignPage() {
  return (
    <main className="mx-auto flex w-full max-w-5xl flex-col gap-3 px-3 py-3">
      <header>
        <h1 className="text-[16px] font-medium text-foreground">Pluri</h1>
        <p className="text-[13px] text-muted-foreground">Design system preview</p>
      </header>

      <Panel title="Color tokens">
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4">
          {tokens.map(([name, hex, swatch]) => (
            <div key={name} className="flex items-center gap-2">
              <span
                className={`size-6 shrink-0 rounded-[4px] border border-border-strong ${swatch}`}
              />
              <span className="min-w-0">
                <span className="block text-[13px] text-foreground">{name}</span>
                <span className="block font-mono text-[11px] text-faint tabular-nums">
                  {hex}
                </span>
              </span>
            </div>
          ))}
        </div>
      </Panel>

      <Panel title="Text">
        <p className="text-[11px] text-faint">11px faint label</p>
        <p className="text-[13px] text-foreground">13px base text</p>
        <p className="text-[13px] text-muted-foreground">13px muted text</p>
        <p className="font-mono text-[13px] tabular-nums text-foreground">
          13px JetBrains Mono 0123456789
        </p>
      </Panel>

      <Panel title="Sample table" bodyClassName="p-0">
        <Table>
          <TableCaption>SAMPLE DATA, NOT REAL</TableCaption>
          <TableHeader>
            <TableRow>
              <TableHead>Pair</TableHead>
              <TableHead>Side</TableHead>
              <TableHead className="text-right">Size</TableHead>
              <TableHead className="text-right">Entry</TableHead>
              <TableHead className="text-right">Mark</TableHead>
              <TableHead className="text-right">PnL</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {sampleRows.map((row) => (
              <TableRow key={row.pair}>
                <TableCell>{row.pair}</TableCell>
                <TableCell>
                  <SideBadge side={row.side} />
                </TableCell>
                <TableCell>
                  <Num value={row.size} decimals={4} align="right" />
                </TableCell>
                <TableCell>
                  <Num value={row.entry} decimals={2} align="right" />
                </TableCell>
                <TableCell>
                  <Num value={row.mark} decimals={2} align="right" />
                </TableCell>
                <TableCell>
                  <Pnl value={row.pnl} decimals={2} align="right" />
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Panel>

      <Panel title="Buttons">
        <div className="flex flex-wrap items-center gap-2">
          <Button>Primary</Button>
          <Button variant="secondary">Secondary</Button>
          <Button variant="destructive">Destructive</Button>
          <Button variant="ghost">Ghost</Button>
          <Button disabled>Disabled</Button>
        </div>
      </Panel>

      <Panel title="Controls">
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="sample-symbol">Symbol</Label>
            <Input id="sample-symbol" placeholder="FAKE-AAA" />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="sample-market">Market</Label>
            <Select
              defaultValue="sample-one"
              items={[
                { value: "sample-one", label: "Sample one" },
                { value: "sample-two", label: "Sample two" },
              ]}
            >
              <SelectTrigger id="sample-market" className="w-full">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="sample-one">Sample one</SelectItem>
                <SelectItem value="sample-two">Sample two</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="flex items-center gap-2">
            <Switch id="sample-switch" defaultChecked />
            <Label htmlFor="sample-switch">Reduce only</Label>
          </div>
          <div className="flex items-center gap-2">
            <Checkbox id="sample-check" defaultChecked />
            <Label htmlFor="sample-check">Post only</Label>
          </div>
        </div>
        <Separator className="my-3" />
        <div className="flex flex-wrap items-center gap-2">
          <Badge>Accent</Badge>
          <Badge variant="secondary">Secondary</Badge>
          <Badge variant="outline">Outline</Badge>
          <Badge variant="destructive">Destructive</Badge>
          <Dialog>
            <DialogTrigger className="inline-flex h-7 items-center rounded-[4px] border border-border bg-secondary px-2.5 text-[13px]">
              Open dialog
            </DialogTrigger>
            <DialogContent>
              <DialogHeader>
                <DialogTitle>Sample dialog</DialogTitle>
                <DialogDescription>
                  Preview only. No account or order is involved.
                </DialogDescription>
              </DialogHeader>
            </DialogContent>
          </Dialog>
          <DropdownMenu>
            <DropdownMenuTrigger className="inline-flex h-7 items-center rounded-[4px] border border-border bg-secondary px-2.5 text-[13px]">
              Menu
            </DropdownMenuTrigger>
            <DropdownMenuContent>
              <DropdownMenuItem>Sample item</DropdownMenuItem>
              <DropdownMenuItem variant="destructive">
                Sample remove
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
          <Tooltip>
            <TooltipTrigger className="inline-flex h-7 items-center rounded-[4px] px-2.5 text-[13px] text-foreground">
              Tooltip
            </TooltipTrigger>
            <TooltipContent>Sample tooltip</TooltipContent>
          </Tooltip>
        </div>
        <div className="mt-3 grid gap-2 sm:grid-cols-2">
          <ScrollArea className="h-[84px] rounded-[4px] border border-border">
            <div className="flex flex-col gap-1 p-2 text-[13px] text-muted-foreground">
              <p>Sample line 1</p>
              <p>Sample line 2</p>
              <p>Sample line 3</p>
              <p>Sample line 4</p>
              <p>Sample line 5</p>
              <p>Sample line 6</p>
            </div>
          </ScrollArea>
          <div className="flex flex-col justify-center gap-2">
            <Skeleton className="h-7 w-full" />
            <Skeleton className="h-7 w-2/3" />
          </div>
        </div>
      </Panel>

      <Panel title="Status">
        <div className="flex flex-wrap gap-4">
          <StatusDot status="connected" />
          <StatusDot status="degraded" />
          <StatusDot status="disconnected" />
          <StatusDot status="unknown" />
        </div>
      </Panel>

      <Panel title="Panel with tabs">
        <Tabs defaultValue="open">
          <TabsList variant="line">
            <TabsTrigger value="open">Open</TabsTrigger>
            <TabsTrigger value="orders">Orders</TabsTrigger>
          </TabsList>
          <TabsContent value="open" className="pt-2 text-[13px] text-foreground">
            Sample open positions
          </TabsContent>
          <TabsContent value="orders" className="pt-2 text-[13px] text-foreground">
            Sample working orders
          </TabsContent>
        </Tabs>
      </Panel>
    </main>
  );
}
