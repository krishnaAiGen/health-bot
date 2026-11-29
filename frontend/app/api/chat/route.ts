import { NextResponse } from "next/server";
import type { DevChatRequest } from "@/lib/types";

// Server-side proxy to the backend's /dev/chat. The backend only accepts loopback clients,
// and calling it from here also avoids CORS in the browser.
const BACKEND_URL = process.env.BACKEND_URL ?? "http://127.0.0.1:8000";

const ERRORS: Record<number, string> = {
  403: "The backend only accepts local requests. Run it on this machine.",
  404: "/dev/chat not found. Start the backend with ENV=dev.",
  409: "The bot is still answering the previous message. Try again in a moment.",
  422: "The backend rejected that message.",
};

export async function POST(request: Request) {
  let body: DevChatRequest;
  try {
    body = (await request.json()) as DevChatRequest;
  } catch {
    return NextResponse.json({ error: "Invalid JSON" }, { status: 400 });
  }
  if (!body.phone || !(body.text || body.payload)) {
    return NextResponse.json({ error: "phone and text or payload are required" }, { status: 400 });
  }

  let res: Response;
  try {
    res = await fetch(`${BACKEND_URL}/dev/chat`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      cache: "no-store",
      signal: AbortSignal.timeout(120_000),
    });
  } catch {
    return NextResponse.json(
      { error: `Can't reach the backend at ${BACKEND_URL}. Is uvicorn running?` },
      { status: 502 },
    );
  }

  if (!res.ok) {
    const message = ERRORS[res.status] ?? `Backend error (${res.status}).`;
    return NextResponse.json({ error: message }, { status: res.status });
  }
  return NextResponse.json(await res.json());
}
