import { apiClient } from "./axios";
import type { ConsultationLanguage, UploadConsultationResponse } from "./consultations";

/** One stretch of the recording already transcribed by the server, during the visit. */
export interface LiveSegment {
  start: number;
  end: number;
  text: string;
}

export interface LiveStatus {
  session_id: string;
  language: string;
  next_seq: number;
  received_seconds: number;
  transcribed_seconds: number;
  segments: LiveSegment[];
  error?: string | null;
}

/**
 * Live recording: the browser sends the recording in pieces while the visit goes on and
 * the server transcribes it as it arrives, so the record is ready seconds after "Stop".
 */
export const liveApi = {
  async start(language: ConsultationLanguage, patientId: string | undefined, extension: string) {
    const form = new FormData();
    form.append("language", language);
    form.append("extension", extension);
    if (patientId?.trim()) form.append("patient_id", patientId.trim());
    const res = await apiClient.post<{ session_id: string; window_seconds: number }>(
      "/api/v1/consultations/live",
      form,
      { headers: { "Content-Type": "multipart/form-data" } }
    );
    return res.data;
  },

  async sendChunk(sessionId: string, seq: number, piece: Blob) {
    const res = await apiClient.post<{ next_seq: number; duplicate: boolean }>(
      `/api/v1/consultations/live/${sessionId}/chunk?seq=${seq}`,
      piece,
      { headers: { "Content-Type": "application/octet-stream" } }
    );
    return res.data;
  },

  async status(sessionId: string): Promise<LiveStatus> {
    const res = await apiClient.get<LiveStatus>(`/api/v1/consultations/live/${sessionId}`);
    return res.data;
  },

  async finish(sessionId: string, lastSeq: number): Promise<UploadConsultationResponse> {
    const res = await apiClient.post<UploadConsultationResponse>(
      `/api/v1/consultations/live/${sessionId}/finish`,
      { last_seq: lastSeq }
    );
    return res.data;
  },

  async cancel(sessionId: string) {
    await apiClient.delete(`/api/v1/consultations/live/${sessionId}`);
  },
};
