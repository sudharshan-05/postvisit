"use client";

import React from "react";
import { useQuery } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { consultationsApi, WorkflowProgressResponse } from "@/lib/api/consultations";
import { queryKeys } from "@/lib/query/keys";

const STAGE_LABELS: Record<string, string> = {
  QUEUED: "Waiting to start",
  VALIDATING_INPUT: "Preparing audio",
  PROCESSING_AUDIO: "Preparing audio",
  DIARIZING: "Separating speakers",
  TRANSCRIBING: "Transcribing",
  VALIDATING_TRANSCRIPT: "Checking transcript",
  EXTRACTING_MEDICAL_DATA: "Extracting medicines",
  VALIDATING_MEDICAL_DATA: "Safety checks",
  PERSISTING_RESULT: "Saving record",
};

/** "Transcribing 42%" from the progress endpoint; percent is null when not known. */
export function describeProgress(p?: WorkflowProgressResponse | null): { label: string; percent: number | null } {
  if (!p) return { label: "Processing", percent: null };
  const asr = p.steps?.find((s) => s.step_id === "transcription");
  const share = asr?.details?.progress;
  if (asr?.status === "running" && typeof share === "number") {
    const pct = Math.round(share * 100);
    return { label: `Transcribing ${pct}%`, percent: pct };
  }
  const stage = (p.current_step || "").toUpperCase();
  return { label: STAGE_LABELS[stage] || "Processing", percent: null };
}

/** Live progress of one consultation that is being processed, polled every 3 s. */
export function ProcessingProgress({ consultationId }: { consultationId: string }) {
  const { data } = useQuery({
    queryKey: queryKeys.consultationProgress(consultationId),
    queryFn: () => consultationsApi.getProgress(consultationId),
    refetchInterval: 3000,
    enabled: !!consultationId,
  });
  const { label, percent } = describeProgress(data);

  return (
    <span
      className="inline-flex items-center gap-1.5 rounded-full bg-[#E0F2FE] px-2.5 py-1 text-[11px] font-semibold text-[#075985] border border-[#BAE6FD]"
      aria-live="polite"
    >
      <RefreshCw className="h-3 w-3 animate-spin" aria-hidden="true" />
      <span>{label}</span>
      {percent !== null && (
        <span className="h-1.5 w-12 rounded-full bg-white/80 overflow-hidden" aria-hidden="true">
          <span className="block h-full bg-[#0284C7]" style={{ width: `${percent}%` }} />
        </span>
      )}
    </span>
  );
}
