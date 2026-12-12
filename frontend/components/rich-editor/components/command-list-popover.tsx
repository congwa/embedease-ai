"use client";

import { forwardRef } from "react";
import type { Command } from "../command";
import { CommandOptions, type CommandListRef } from "./command-list";

interface CommandListPopoverProps {
  items: Command[];
  command: (item: Command) => void;
}

export type CommandListPopoverRef = CommandListRef;

/** 命令浮层复用内嵌列表，编辑器把快捷键转交给同一个选择逻辑。 */
export const CommandListPopover = forwardRef<CommandListPopoverRef, CommandListPopoverProps>(
  (props, ref) => <CommandOptions {...props} ref={ref} popover />
);

CommandListPopover.displayName = "CommandListPopover";

export default CommandListPopover;
