import type { Metadata } from "next";

import { ConsoleShell } from "@/components/console-shell";
import { ReplayComparison } from "@/components/replay-comparison";

export const metadata: Metadata = { title: "Replay comparison" };

interface ReplayPageProps {
  searchParams: Promise<{ failure?: string; unreachable?: string }>;
}

export default async function ReplayPage({ searchParams }: ReplayPageProps) {
  const { failure = "", unreachable = "" } = await searchParams;
  return (
    <ConsoleShell>
      <ReplayComparison
        key={`${failure}:${unreachable}`}
        initialFailureId={failure}
        initialUnreachableId={unreachable}
      />
    </ConsoleShell>
  );
}
