"use client";

import { useEffect, useRef } from "react";
import { useRouter } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { doctorApi } from "@/lib/api/doctor";
import { notifyDoctor } from "@/lib/notify";
import type { ConsultationQueueItem } from "@/types";

/** Query key of the notifier's own poll; invalidate it right after queuing a consultation. */
export const READY_NOTIFIER_KEY = ["doctor", "ready-notifier"] as const;

const PROCESSING = new Set(["PROCESSING", "processing", "queued"]);
const READY = new Set(["PENDING REVIEW", "pending_doctor_review", "awaiting_review"]);
const NEEDS_REVIEW = new Set(["NEEDS REVIEW", "needs_review"]);
const FAILED = new Set(["FAILED", "failed"]);
const RECENT_MS = 10 * 60 * 1000;

function idOf(c: ConsultationQueueItem): string {
  return c.consultation_id || c.id || "";
}

/**
 * Tells the doctor when a consultation finishes processing, wherever they are in the
 * doctor pages: a toast with an "Open" button, and a desktop notification when allowed.
 * Polls the queue every 4 s while something is processing, every 15 s otherwise.
 */
export function ReadyNotifier() {
  const router = useRouter();
  const queryClient = useQueryClient();
  const seen = useRef<Map<string, string> | null>(null);

  const { data } = useQuery({
    queryKey: READY_NOTIFIER_KEY,
    queryFn: () => doctorApi.listConsultations({ filter_type: "all", page: 1, page_size: 50 }),
    refetchInterval: (query) =>
      (query.state.data?.consultations || []).some((c) => PROCESSING.has(c.status)) ? 4000 : 15000,
    refetchIntervalInBackground: true,
  });

  useEffect(() => {
    const items = data?.consultations;
    if (!items) return;
    const before = seen.current;
    const now = new Map(items.map((c) => [idOf(c), c.status] as [string, string]));
    seen.current = now;
    if (!before) return; // first load: nothing has changed yet

    let changed = false;
    for (const c of items) {
      const id = idOf(c);
      const was = before.get(id);
      const created = Date.parse(c.created_at || c.consultation_date || "");
      // Finished since the last poll, or new and already finished (a live recording can
      // be ready within seconds, between two polls).
      const justFinished =
        (was !== undefined && PROCESSING.has(was) && !PROCESSING.has(c.status)) ||
        (was === undefined && !Number.isNaN(created) && Date.now() - created < RECENT_MS);
      if (!justFinished || PROCESSING.has(c.status)) continue;

      const url = `/doctor/consultations/${id}`;
      const who = c.patient_name || (c.patient_id ? `patient ${c.patient_id}` : `consultation ${id.slice(0, 8)}`);
      const open = { label: "Open", onClick: () => router.push(url) };
      if (READY.has(c.status)) {
        toast.success(`Record ready for review: ${who}`, { action: open, duration: 15000 });
        notifyDoctor("Record ready for review", who, url);
        changed = true;
      } else if (NEEDS_REVIEW.has(c.status)) {
        toast.warning(`Needs your review: ${who}`, { action: open, duration: 15000 });
        notifyDoctor("Consultation needs your review", who, url);
        changed = true;
      } else if (FAILED.has(c.status)) {
        toast.error(`Processing failed: ${who}`, { action: open, duration: 15000 });
        notifyDoctor("Processing failed", who, url);
        changed = true;
      }
    }
    if (changed) queryClient.invalidateQueries({ queryKey: ["doctor", "queue"] });
  }, [data, queryClient, router]);

  return null;
}
