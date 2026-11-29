/** Shapes of POST /dev/chat (app/dev/router.py). */

export type Button = [payload: string, title: string];

export interface SentMessage {
  kind: "text" | "buttons" | "template";
  body: string;
  buttons: Button[];
}

export interface DevChatRequest {
  phone: string;
  channel_id: string;
  text?: string;
  payload?: string;
}

export interface DevChatResponse {
  sent: SentMessage[];
}

export type ChatEntry =
  | { id: string; from: "patient"; text: string; tapped?: boolean }
  | { id: string; from: "bot"; message: SentMessage }
  | { id: string; from: "error"; text: string };
