"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import type { Button, ChatEntry, DevChatRequest, DevChatResponse } from "@/lib/types";

// Seed data (app/seed.py): phones of the demo patients and the two hospital channels.
const PHONES = ["+919800000001", "+919800000002", "+919800000003"];
const CHANNELS = [
  { id: "100000000000001", label: "Lotus Multispeciality (Mumbai)" },
  { id: "100000000000002", label: "Cauvery Care (Bengaluru)" },
];

let counter = 0;
const nextId = () => `${Date.now()}-${counter++}`;

export default function ChatPage() {
  const [phone, setPhone] = useState(PHONES[0]);
  const [channel, setChannel] = useState(CHANNELS[0].id);
  const [entries, setEntries] = useState<ChatEntry[]>([]);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const endRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [entries, busy]);

  async function send(request: Omit<DevChatRequest, "phone" | "channel_id">, shown: ChatEntry) {
    setEntries((e) => [...e, shown]);
    setBusy(true);
    try {
      const res = await fetch("/api/chat", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ phone, channel_id: channel, ...request }),
      });
      const data = (await res.json()) as DevChatResponse & { error?: string };
      if (!res.ok) throw new Error(data.error ?? `Request failed (${res.status})`);
      const replies: ChatEntry[] = data.sent.map((message) => ({
        id: nextId(),
        from: "bot",
        message,
      }));
      setEntries((e) => [...e, ...replies]);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Something went wrong";
      setEntries((e) => [...e, { id: nextId(), from: "error", text: message }]);
    } finally {
      setBusy(false);
      inputRef.current?.focus();
    }
  }

  function onSubmit(event: FormEvent) {
    event.preventDefault();
    const value = text.trim();
    if (!value || busy) return;
    setText("");
    void send({ text: value }, { id: nextId(), from: "patient", text: value });
  }

  function tap([payload, title]: Button) {
    if (busy) return;
    void send({ payload }, { id: nextId(), from: "patient", text: title, tapped: true });
  }

  function switchUser(update: () => void) {
    update();
    setEntries([]); // a different phone or channel is a different WhatsApp thread
  }

  return (
    <main className="shell">
      <header className="bar">
        <div>
          <h1>Health Bot</h1>
          <p className="sub">Dev chat over /dev/chat with the fake WhatsApp client</p>
        </div>
        <div className="controls">
          <label>
            Patient phone
            <input
              list="phones"
              value={phone}
              onChange={(e) => switchUser(() => setPhone(e.target.value))}
              disabled={busy}
            />
            <datalist id="phones">
              {PHONES.map((p) => (
                <option key={p} value={p} />
              ))}
            </datalist>
          </label>
          <label>
            Hospital number
            <select
              value={channel}
              onChange={(e) => switchUser(() => setChannel(e.target.value))}
              disabled={busy}
            >
              {CHANNELS.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.label}
                </option>
              ))}
            </select>
          </label>
        </div>
      </header>

      <section className="log" aria-live="polite">
        {entries.length === 0 && (
          <p className="empty">
            Say hi, or try &ldquo;Book a cardiologist tomorrow evening&rdquo;.
          </p>
        )}
        {entries.map((entry) => {
          if (entry.from === "patient") {
            return (
              <div key={entry.id} className="row right">
                <div className={`bubble patient${entry.tapped ? " tapped" : ""}`}>
                  {entry.tapped ? `▸ ${entry.text}` : entry.text}
                </div>
              </div>
            );
          }
          if (entry.from === "error") {
            return (
              <div key={entry.id} className="row center">
                <div className="error">{entry.text}</div>
              </div>
            );
          }
          const { message } = entry;
          return (
            <div key={entry.id} className="row left">
              <div className="bubble bot">
                {message.kind === "template" && <span className="tag">template</span>}
                <div className="text">{message.body}</div>
                {message.buttons.length > 0 && (
                  <div className="buttons">
                    {message.buttons.map((b) => (
                      <button key={b[0]} type="button" onClick={() => tap(b)} disabled={busy}>
                        {b[1]}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            </div>
          );
        })}
        {busy && (
          <div className="row left">
            <div className="bubble bot typing" aria-label="Bot is typing">
              <span />
              <span />
              <span />
            </div>
          </div>
        )}
        <div ref={endRef} />
      </section>

      <form className="composer" onSubmit={onSubmit}>
        <input
          ref={inputRef}
          value={text}
          onChange={(e) => setText(e.target.value)}
          placeholder="Type a message"
          maxLength={4096}
          autoFocus
        />
        <button type="submit" disabled={busy || !text.trim()}>
          Send
        </button>
      </form>
    </main>
  );
}
