import type { NextConfig } from "next";

if (process.env.NODE_ENV === "production" && !process.env.NEXT_PUBLIC_API_BASE_URL) {
  throw new Error(
    "NEXT_PUBLIC_API_BASE_URL is not set. Set it in .env.local for production builds (see .env.example)."
  );
}

const nextConfig: NextConfig = {
  /* config options here */
};

export default nextConfig;
