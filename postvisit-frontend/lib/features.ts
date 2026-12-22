/**
 * Feature flags for the demo build.
 * Lab report upload/OCR is hidden from the demo (not deleted): set
 * NEXT_PUBLIC_ENABLE_LAB_REPORTS=true to show it again.
 */
export const LAB_REPORTS_ENABLED = process.env.NEXT_PUBLIC_ENABLE_LAB_REPORTS === "true";
