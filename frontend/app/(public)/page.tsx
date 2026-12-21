import type { Metadata } from "next";
import Link from "next/link";

import { Button } from "@/components/ui/button";

export const metadata: Metadata = {
  title: { absolute: "Outly: email outreach from your own mailboxes" },
};

const features = [
  {
    title: "Send from mailboxes you already use",
    text: "Connect Gmail, Microsoft 365 or any SMTP mailbox. Daily limits and sending windows keep each one at a steady pace.",
  },
  {
    title: "Write a sequence once",
    text: "Build the first email and its follow-ups, choose the wait between them, and Outly sends each step on schedule.",
  },
  {
    title: "Handle replies in one inbox",
    text: "Replies to your outreach appear together, whichever mailbox they reached. Follow-ups to that person stop.",
  },
  {
    title: "Respect every opt-out",
    text: "Campaign emails carry an unsubscribe link. Anyone who uses it goes on your suppression list and is not emailed again.",
  },
  {
    title: "Keep your lead data organised",
    text: "Import leads from CSV, group them into lists, and sync campaign results to a Google Sheet you share.",
  },
  {
    title: "See what is working",
    text: "Track sent, bounced, opened and replied for each campaign, and spot delivery problems early.",
  },
];

const sequence = [
  { day: "Day 1", text: "First email sent" },
  { day: "Day 4", text: "Follow-up sent in the same thread" },
  { day: "Day 5", text: "Reply received, remaining follow-ups stopped" },
];

export default function HomePage() {
  return (
    <>
      <section className="bg-ink-900 text-white">
        <div className="mx-auto grid max-w-5xl gap-12 px-4 py-16 sm:px-6 sm:py-24 lg:grid-cols-[3fr_2fr] lg:items-center">
          <div>
            <h1 className="text-4xl font-bold leading-tight tracking-tight sm:text-5xl">
              Email outreach from your own mailboxes
            </h1>
            <p className="mt-5 max-w-xl text-lg leading-8 text-ink-300">
              Outly helps sales teams send personalised email sequences, follow up on
              time and answer every reply from one place.
            </p>
            <div className="mt-8 flex flex-wrap gap-3">
              <Button asChild>
                <Link href="/auth/signup">Create an account</Link>
              </Button>
              <Button asChild variant="outline">
                <Link href="/auth/login">Sign in</Link>
              </Button>
            </div>
          </div>
          <div className="rounded-xl border border-white/10 bg-ink-800 p-6">
            <h2 className="text-sm font-semibold">An example sequence</h2>
            <ol className="mt-4 divide-y divide-white/10">
              {sequence.map(({ day, text }) => (
                <li key={day} className="flex gap-4 py-3 text-sm leading-6">
                  <span className="w-12 shrink-0 font-semibold text-brand-300">{day}</span>
                  <span className="text-ink-300">{text}</span>
                </li>
              ))}
            </ol>
          </div>
        </div>
      </section>

      <section className="mx-auto max-w-5xl px-4 py-16 sm:px-6">
        <h2 className="text-2xl font-bold tracking-tight text-slate-900">What Outly does</h2>
        <dl className="mt-8 grid gap-x-10 gap-y-8 sm:grid-cols-2 lg:grid-cols-3">
          {features.map(({ title, text }) => (
            <div key={title}>
              <dt className="font-semibold text-slate-900">{title}</dt>
              <dd className="mt-2 text-sm leading-6 text-slate-600">{text}</dd>
            </div>
          ))}
        </dl>
      </section>

      <section className="border-t border-slate-200 bg-slate-50">
        <div className="mx-auto max-w-5xl px-4 py-16 sm:px-6">
          <h2 className="text-2xl font-bold tracking-tight text-slate-900">
            Why Outly asks for access to Gmail
          </h2>
          <div className="mt-4 max-w-2xl space-y-4 leading-7 text-slate-600">
            <p>
              When you connect a Gmail account, Outly asks permission to send email, so
              your campaigns go out from your address. It also asks to read email, so it
              can find replies and bounces and stop follow-ups.
            </p>
            <p>
              Outly checks inbox messages for these matches and does not save unrelated
              email. You can disconnect a mailbox at any time. The{" "}
              <Link href="/privacy" className="font-medium text-brand-700 underline">
                Privacy Policy
              </Link>{" "}
              has the details.
            </p>
          </div>
        </div>
      </section>
    </>
  );
}
