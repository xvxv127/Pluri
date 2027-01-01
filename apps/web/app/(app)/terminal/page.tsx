import { PageHeader } from "@/components/shell/page-header";
import { OrderTicket } from "@/components/terminal/order-ticket";
import { Panel } from "@/components/terminal/panel";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

const EMPTY = "Available after an exchange account is connected.";

const bottomTabs = [
  { value: "positions", label: "Positions" },
  { value: "open-orders", label: "Open orders" },
  { value: "order-history", label: "Order history" },
  { value: "executions", label: "Executions" },
] as const;

export default function TerminalPage() {
  const ticketEnabled =
    process.env.NEXT_PUBLIC_ORDER_TICKET_ENABLED === "true";

  return (
    <div className="flex h-full min-h-0 flex-col md:overflow-hidden">
      <PageHeader title="Terminal" />
      <div className="flex min-h-0 flex-1 flex-col gap-2 overflow-auto p-2 md:overflow-hidden">
        <div className="flex flex-col gap-2 md:min-h-0 md:flex-1 md:flex-row">
          <Panel
            title="Chart"
            className="flex min-h-64 flex-col md:min-h-0 md:flex-1"
            bodyClassName="flex flex-1 items-center text-muted-foreground"
          >
            {EMPTY}
          </Panel>
          <div
            className={
              ticketEnabled
                ? "flex w-full shrink-0 flex-col gap-2 md:w-80"
                : "flex w-full shrink-0 flex-col gap-2 md:w-60"
            }
          >
            <Panel
              title="Order book"
              className="flex min-h-32 flex-col md:flex-1"
              bodyClassName="text-muted-foreground"
            >
              {EMPTY}
            </Panel>
            <Panel
              title="Order ticket"
              className="flex min-h-32 flex-col md:flex-1"
              bodyClassName={
                ticketEnabled
                  ? "min-h-0 overflow-auto"
                  : "text-muted-foreground"
              }
            >
              {ticketEnabled ? <OrderTicket /> : EMPTY}
            </Panel>
          </div>
        </div>
        <Panel
          title="Activity"
          className="flex min-h-44 shrink-0 flex-col md:h-44"
          bodyClassName="min-h-0 min-w-0 flex-1 overflow-hidden"
        >
          <Tabs defaultValue="positions" className="min-h-0 w-full min-w-0">
            <TabsList
              variant="line"
              className="w-full max-w-full justify-start overflow-x-auto"
            >
              {bottomTabs.map((tab) => (
                <TabsTrigger key={tab.value} value={tab.value}>
                  {tab.label}
                </TabsTrigger>
              ))}
            </TabsList>
            {bottomTabs.map((tab) => (
              <TabsContent
                key={tab.value}
                value={tab.value}
                className="text-muted-foreground"
              >
                {EMPTY}
              </TabsContent>
            ))}
          </Tabs>
        </Panel>
      </div>
    </div>
  );
}
