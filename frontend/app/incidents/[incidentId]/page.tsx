import type { Metadata } from "next";

import { ConsoleShell } from "@/components/console-shell";
import { IncidentDetailView } from "@/components/incident-detail";

export const metadata: Metadata = { title: "Incident detail" };

interface IncidentPageProps {
  params: Promise<{ incidentId: string }>;
}

export default async function IncidentPage({ params }: IncidentPageProps) {
  const { incidentId } = await params;
  return (
    <ConsoleShell>
      <IncidentDetailView key={incidentId} incidentId={incidentId} />
    </ConsoleShell>
  );
}
