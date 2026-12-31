"use client";

import { createContext, useContext } from "react";

import type { ApiError } from "@/lib/api";
import type { Environment, Me } from "@/lib/types";

export interface ConsoleContextValue {
  principalKey: string;
  me: Me | null;
  meLoading: boolean;
  meError: ApiError | null;
  environments: Environment[] | null;
  environmentsLoading: boolean;
  environmentsError: ApiError | null;
}

export const ConsoleContext = createContext<ConsoleContextValue | null>(null);

export function useConsole(): ConsoleContextValue {
  const value = useContext(ConsoleContext);
  if (!value) throw new Error("useConsole must be used inside ConsoleShell");
  return value;
}
