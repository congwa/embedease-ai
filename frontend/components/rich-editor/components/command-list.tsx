"use client";

import { forwardRef, useImperativeHandle, useState, type Ref } from "react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { Command } from "../types";

interface CommandListProps<T> {
  items: T[];
  command: (item: T) => void;
}

export interface CommandListRef {
  onKeyDown: (event: KeyboardEvent) => boolean;
}

type CommandOption = Pick<Command, "id" | "title" | "description" | "icon">;

/** 普通列表和浮层共享键盘导航。候选集合或顺序变化时，自首项重新选择。 */
export function CommandOptions<T extends CommandOption>({
  items,
  ...props
}: CommandListProps<T> & { popover?: boolean; ref: Ref<CommandListRef> }) {
  return <CommandSelection key={JSON.stringify(items.map((item) => item.id))} items={items} {...props} />;
}

/** 只在浮层内阻止编辑器自身的方向键和换行行为。 */
function CommandSelection<T extends CommandOption>({
  items,
  command,
  popover,
  ref,
}: CommandListProps<T> & { popover?: boolean; ref: Ref<CommandListRef> }) {
  const [selectedIndex, setSelectedIndex] = useState(0);

  useImperativeHandle(ref, () => ({
    onKeyDown: (event: KeyboardEvent) => {
      if (!items.length || !["ArrowUp", "ArrowDown", "Enter"].includes(event.key)) {
        return false;
      }
      if (popover) event.preventDefault();
      if (event.key === "Enter") {
        command(items[selectedIndex]);
      } else {
        const step = event.key === "ArrowUp" ? -1 : 1;
        setSelectedIndex((index) => (index + step + items.length) % items.length);
      }
      return true;
    },
  }));

  return (
    <div
      className={cn(
        popover && "rounded-lg border border-zinc-200 bg-white shadow-lg dark:border-zinc-700 dark:bg-zinc-800",
        items.length ? "max-h-[300px] overflow-y-auto py-1" : "p-3 text-center text-sm text-zinc-500",
        popover && items.length > 0 && "w-64"
      )}
    >
      {!items.length && "没有找到匹配的命令"}
      {items.map((item, index) => {
        const Icon = item.icon;
        return (
          <Button
            key={item.id}
            variant="ghost"
            type="button"
            onClick={() => command(item)}
            className={cn(
              "flex h-auto w-full items-center justify-start gap-3 rounded-none px-3 py-2 text-left text-sm transition-colors",
              index === selectedIndex
                ? "bg-zinc-100 dark:bg-zinc-700"
                : "hover:bg-zinc-50 dark:hover:bg-zinc-800"
            )}
          >
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded bg-zinc-100 dark:bg-zinc-700">
              <Icon className="h-4 w-4 text-zinc-600 dark:text-zinc-400" />
            </div>
            <div className="flex-1 overflow-hidden">
              <div className="truncate font-medium">{item.title}</div>
              <div className="truncate text-xs font-normal text-zinc-500">{item.description}</div>
            </div>
          </Button>
        );
      })}
    </div>
  );
}

/** 内嵌命令列表保留编辑器原有的事件消费约定。 */
export const CommandList = forwardRef<CommandListRef, CommandListProps<Command>>(
  (props, ref) => <CommandOptions {...props} ref={ref} />
);

CommandList.displayName = "CommandList";

export default CommandList;
