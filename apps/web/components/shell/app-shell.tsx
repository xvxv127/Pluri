"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { Menu } from "lucide-react";
import { cn } from "cn";
import { navItems } from "@/components/shell/nav-items";
import { UserMenu } from "@/components/shell/user-menu";
import { StatusDot } from "@/components/terminal/status-dot";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";

const metrics = ["Equity", "Unrealized PnL", "Margin used"] as const;

export function AppShell({
  email,
  children,
}: {
  email: string | null;
  children: React.ReactNode;
}) {
  return (
    <div className="flex h-dvh min-h-0 flex-col overflow-hidden bg-background">
      <header className="flex h-10 shrink-0 items-center gap-2 border-b border-border bg-panel px-2">
        <MobileNav />
        <Link
          href="/dashboard"
          className="shrink-0 text-[13px] font-medium tracking-tight text-foreground"
        >
          Pluri
        </Link>
        <div className="hidden min-w-0 items-center gap-3 pl-3 md:flex">
          {metrics.map((label) => (
            <Tooltip key={label}>
              <TooltipTrigger className="inline-flex h-7 items-center gap-1.5 text-[12px]">
                <span className="text-faint">{label}</span>
                <span className="font-mono text-foreground">—</span>
              </TooltipTrigger>
              <TooltipContent>No accounts connected yet</TooltipContent>
            </Tooltip>
          ))}
        </div>
        <div className="ml-auto flex min-w-0 items-center gap-2">
          <StatusDot
            status="unknown"
            label="No accounts connected"
            className="min-w-0 shrink text-[12px] [&_[data-status-label]]:truncate"
          />
          <UserMenu email={email} />
        </div>
      </header>
      <div className="flex min-h-0 flex-1">
        <nav className="hidden w-44 shrink-0 flex-col gap-0.5 border-r border-border bg-panel p-1.5 md:flex">
          {navItems.map((item) => (
            <NavLink
              key={item.href}
              href={item.href}
              label={item.label}
              icon={item.icon}
            />
          ))}
        </nav>
        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
          {children}
        </div>
      </div>
    </div>
  );
}

function NavLink({
  href,
  label,
  icon: Icon,
}: {
  href: string;
  label: string;
  icon: (typeof navItems)[number]["icon"];
}) {
  const pathname = usePathname();
  const active = pathname === href || pathname.startsWith(`${href}/`);

  return (
    <Link
      href={href}
      aria-current={active ? "page" : undefined}
      className={cn(
        "flex h-7 items-center gap-2 rounded-[4px] px-2 text-[13px] text-muted-foreground",
        active && "bg-panel-raised text-accent",
      )}
    >
      <Icon className="size-3.5 shrink-0" />
      {label}
    </Link>
  );
}

function MobileNav() {
  const pathname = usePathname();

  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        className="inline-flex size-7 items-center justify-center rounded-[4px] text-foreground md:hidden"
        aria-label="Open navigation"
      >
        <Menu className="size-4" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="min-w-44">
        {navItems.map((item) => {
          const active =
            pathname === item.href || pathname.startsWith(`${item.href}/`);
          return (
            <DropdownMenuItem
              key={item.href}
              className={active ? "text-accent" : undefined}
              render={<Link href={item.href} />}
            >
              {item.label}
            </DropdownMenuItem>
          );
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
