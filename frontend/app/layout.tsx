import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Health Bot Dev Chat",
  description: "Talk to the hospital appointment agent through /dev/chat",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
