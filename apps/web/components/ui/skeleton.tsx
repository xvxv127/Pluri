import { cn } from "cn"

function Skeleton({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="skeleton"
      className={cn("rounded-[4px] bg-panel-raised", className)}
      {...props}
    />
  )
}

export { Skeleton }
