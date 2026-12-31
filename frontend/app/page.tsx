import type { Metadata } from "next";

import { ConsoleShell } from "@/components/console-shell";
import { IncidentQueue } from "@/components/incident-queue";

export const metadata: Metadata = { title: "Incident queue" };

export default function QueuePage() {
  return <ConsoleShell><IncidentQueue /></ConsoleShell>;
}
