import { apiClient } from "./axios";
import { ConsultationDetail, ConsultationQueueItem, DiarizedTurn } from "@/types";

export interface UploadConsultationResponse {
  consultation_id: string;
  status: string;
  workflow_job_id?: string;
  filename?: string;
}

/** How far speech recognition is, written by the worker every few seconds. */
export interface TranscriptionDetails {
  progress?: number;
  transcribed_seconds?: number;
  audio_seconds?: number;
  /** Seconds already transcribed during a live recording, reused by the job. */
  live_seconds_reused?: number;
}

export interface ProgressStep {
  step_id: string;
  title: string;
  description?: string;
  status: "pending" | "running" | "completed" | "failed" | "needs_review" | "not_configured" | string;
  details?: TranscriptionDetails | null;
}

/** GET /api/v1/consultations/{id}/progress */
export interface WorkflowProgressResponse {
  consultation_id: string;
  status: string;
  current_step?: string;
  elapsed_time_sec?: number;
  total_steps?: number;
  completed_steps?: number;
  is_terminal?: boolean;
  steps: ProgressStep[];
}

export type ConsultationLanguage = "ta" | "en";

export interface UploadOptions {
  /** Spoken language: "ta" (Tamil, IndicConformer) or "en" (English, Whisper). */
  language?: ConsultationLanguage;
  /** Patient the consultation belongs to; only this patient sees it in the portal. */
  patientId?: string;
}

/** A medication the server could not ground in the transcript. Blocks sign-off until resolved. */
export interface UnsupportedItem {
  id: string;
  medication_index: number;
  medication_name: string | null;
  check: "evidence" | "name" | "strength" | "spelling" | "duration" | "dose_range" | "frequency";
  reason: string;
  /** For "spelling": known medicines the heard name sounds like; for "dose_range": likely strengths. */
  suggestions?: string[];
  /** The field value the flag is about ("500 mg"); a doctor's edit of that field answers it. */
  value?: string | null;
  /** For "dose_range": the usual adult single dose, e.g. "1.25 mg to 10 mg". */
  usual_range?: string;
}

/** An irregularity found in the transcript after speech recognition. */
export interface TranscriptCheck {
  id: string;
  kind: string;
  /** "warning" needs the doctor's acknowledgement at sign-off; "info" does not. */
  severity: "warning" | "info";
  message: string;
  start?: number | null;
  end?: number | null;
}

export const consultationsApi = {
  async upload(
    file: File | Blob,
    sync: boolean = false,
    filenameOverride?: string,
    options: UploadOptions = {}
  ): Promise<UploadConsultationResponse> {
    const formData = new FormData();
    const finalName = filenameOverride || (file instanceof File ? file.name : "encounter_audio.wav");
    formData.append("file", file, finalName);
    formData.append("language", options.language || "ta");
    if (options.patientId?.trim()) formData.append("patient_id", options.patientId.trim());

    const res = await apiClient.post<UploadConsultationResponse>(
      `/api/v1/consultations/process?sync=${sync}`,
      formData,
      {
        headers: { "Content-Type": "multipart/form-data" },
      }
    );
    return res.data;
  },

  async getById(id: string): Promise<ConsultationDetail> {
    const res = await apiClient.get<any>(`/api/v1/consultations/${id}`);
    const raw = res.data;

    // Normalize transcript turns into DiarizedTurn[]
    let diarized: DiarizedTurn[] = [];
    if (Array.isArray(raw.transcript)) {
      diarized = raw.transcript.map((t: any) => ({
        speaker: t.speaker || (t.speaker_role === "doctor" ? "Doctor" : "Speaker"),
        speaker_role: t.speaker_role || (t.speaker?.toLowerCase().includes("doc") ? "doctor" : "patient"),
        start: t.start ?? t.start_time ?? 0,
        end: t.end ?? t.end_time ?? 0,
        start_time: t.start ?? t.start_time ?? 0,
        end_time: t.end ?? t.end_time ?? 0,
        text: t.text || "",
        translated_text: t.translated_text || t.translation || t.text || "",
      }));
    } else if (typeof raw.transcript === "string" && raw.transcript.trim().startsWith("[")) {
      try {
        const parsed = JSON.parse(raw.transcript);
        if (Array.isArray(parsed)) {
          diarized = parsed.map((t: any) => ({
            speaker: t.speaker || "Speaker",
            speaker_role: t.speaker?.toLowerCase().includes("doc") ? "doctor" : "patient",
            start: t.start ?? 0,
            end: t.end ?? 0,
            start_time: t.start ?? 0,
            end_time: t.end ?? 0,
            text: t.text || "",
            translated_text: t.translated_text || t.text || "",
          }));
        }
      } catch {
        // Fall back to raw string
      }
    }

    const medRecord = raw.medical_record || raw.medical_data || {};
    const patientObj = medRecord.patient || {};
    const cid = raw.consultation_id || raw.id || id;

    return {
      id: cid,
      consultation_id: cid,
      // Never invent a patient: an unassigned consultation must look unassigned.
      patient_id: raw.patient_id || patientObj.patient_id || "",
      patient_name: patientObj.name || raw.patient_name || undefined,
      language: raw.language || raw.input?.language,
      patient_age: patientObj.age || raw.patient_age,
      patient_gender: patientObj.gender || raw.patient_gender,
      status: raw.status || "processing",
      active_step: raw.current_step || raw.active_step,
      current_step: raw.current_step || raw.active_step,
      doctor_reviewed: !raw.requires_doctor_review,
      requires_doctor_review: raw.requires_doctor_review,
      input: raw.input,
      audio_metadata: {
        duration: raw.input?.duration_seconds,
        original_filename: raw.input?.filename,
      },
      media_storage_path: raw.media_storage_path,
      created_at: raw.created_at || new Date().toISOString(),
      updated_at: raw.updated_at,
      medical_record: medRecord,
      medical_data: medRecord,
      diarized_transcript: diarized,
      transcript: raw.transcript,
      validation: raw.validation,
      error: raw.error,
    };
  },

  async getProgress(id: string): Promise<WorkflowProgressResponse> {
    const res = await apiClient.get<WorkflowProgressResponse>(`/api/v1/consultations/${id}/progress`);
    return res.data;
  },

  async list(limit = 50, offset = 0): Promise<{ consultations: ConsultationQueueItem[]; total: number }> {
    const res = await apiClient.get<any>(`/api/v1/consultations?limit=${limit}&offset=${offset}`);
    const items = res.data?.items || res.data?.consultations || [];
    return {
      consultations: items.map((i: any) => ({
        ...i,
        id: i.consultation_id || i.id,
        consultation_id: i.consultation_id || i.id,
      })),
      total: res.data?.total || items.length,
    };
  },

  async review(
    consultationId: string,
    payload: {
      doctor_name?: string; // ignored by the server: the signer comes from the login token
      decision: "approved" | "rejected" | "amended";
      notes?: string;
      corrected_medical_record?: any;
      confirmed_unsupported_item_ids?: string[];
    }
  ) {
    const res = await apiClient.post(`/api/v1/consultations/${consultationId}/review`, payload);
    return res.data;
  }
};
