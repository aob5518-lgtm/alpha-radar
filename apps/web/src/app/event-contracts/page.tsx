import { notFound } from "next/navigation";

import { EventSimulator } from "@/components/event-simulator";
import { EventContractModes } from "@/components/event-contract-modes";
import { validAlertId } from "@/lib/event-alerts";
import { getTranslations } from "@/lib/i18n/server";

export const dynamic = "force-dynamic";

export default async function EventSimulatorPage({
  searchParams,
}: {
  searchParams: Promise<{
    intent?: string | string[];
    signal?: string | string[];
    mode?: string | string[];
  }>;
}) {
  if (process.env.EVENT_SIMULATOR_ENABLED !== "true") notFound();
  const { locale, messages } = await getTranslations();
  const { intent, signal, mode } = await searchParams;
  const legacy = !signal && (intent !== undefined || mode === "semi-auto");
  const candidate = signal ?? intent;
  const requestedSignal =
    process.env.EVENT_ALERTS_ENABLED === "true" && validAlertId(candidate)
      ? candidate
      : null;
  const paper = (
    <EventSimulator
      locale={locale}
      copy={messages.eventSimulator}
      shadow={messages.chart.eventContracts.shadow}
    />
  );
  return (
    <EventContractModes
      key={
        requestedSignal ??
        (legacy ? "archived" : mode === "paper" ? "paper" : "overview")
      }
      requestedSignal={requestedSignal}
      legacy={legacy}
      openPaper={mode === "paper" && !requestedSignal && !legacy}
      locale={locale}
      copy={messages.chart.eventContracts.shadow}
    >
      {paper}
    </EventContractModes>
  );
}
