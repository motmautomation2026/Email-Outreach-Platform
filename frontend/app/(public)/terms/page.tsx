import type { Metadata } from "next";
import Link from "next/link";

import { LEGAL } from "../legal-details";
import { LegalPage } from "../legal-page";

export const metadata: Metadata = {
  title: "Terms of Service",
  description: "The terms that apply when you use Outly.",
};

export default function TermsPage() {
  return (
    <LegalPage title="Terms of Service">
      <p>
        These terms are an agreement between you and {LEGAL.company}, {LEGAL.address}{" "}
        (&ldquo;we&rdquo;, &ldquo;us&rdquo;), which operates Outly. By creating an account or
        using Outly, you accept them. If you use Outly for an organisation, you confirm that
        you may accept them on its behalf.
      </p>

      <h2>The service</h2>
      <p>
        Outly lets you manage leads, send email sequences from mailboxes you connect, and
        handle the replies. Features may change over time.
      </p>

      <h2>Your account</h2>
      <p>
        You must be at least 18 and give accurate information. Keep your sign-in details
        private. You are responsible for activity in your account, and workspace owners are
        responsible for the members they invite. Tell us promptly about any unauthorised use.
      </p>

      <h2>Your sending responsibilities</h2>
      <p>You decide who to contact and what to send. You agree to:</p>
      <ul>
        <li>
          follow the laws that apply to your emails and data, such as CAN-SPAM, GDPR, ePrivacy
          rules and CASL;
        </li>
        <li>have a lawful basis, and consent where required, to contact each person;</li>
        <li>identify yourself truthfully and include a postal address where required;</li>
        <li>honour opt-outs and keep the unsubscribe link working;</li>
        <li>connect only mailboxes you are authorised to use;</li>
        <li>follow the rules of your email provider, including Google and Microsoft.</li>
      </ul>

      <h2>What you must not do</h2>
      <ul>
        <li>Send unlawful spam, phishing, malware, or fraudulent or misleading email.</li>
        <li>Impersonate others, or harass or threaten anyone.</li>
        <li>Upload data you obtained unlawfully or have no right to use.</li>
        <li>Email people who have opted out, or work around limits and suppression lists.</li>
        <li>
          Try to access another workspace, disrupt the service, or test its security without
          our written permission.
        </li>
        <li>Resell Outly without our written permission.</li>
      </ul>

      <h2>Your content and data</h2>
      <p>
        You keep ownership of your content and data. You give us permission to host, process
        and send it as needed to provide Outly. Our{" "}
        <Link href="/privacy">Privacy Policy</Link> explains how we handle personal data.
      </p>

      <h2>AI-generated content</h2>
      <p>
        AI features can produce inaccurate text. You are responsible for reviewing their
        output and for the emails sent from your workspace.
      </p>

      <h2>Other services</h2>
      <p>
        Outly works with services such as Gmail, Microsoft 365 and Google Sheets. Their own
        terms apply to them, and we are not responsible for their availability or for action
        they take on your account.
      </p>

      <h2>Fees</h2>
      <p>
        If we introduce or agree paid plans with you, we will tell you the price and payment
        terms before you are charged.
      </p>

      <h2>Suspension and ending your use</h2>
      <p>
        You can stop using Outly at any time, and a workspace owner can delete the workspace.
        We may pause sending, or suspend or close an account, if we reasonably believe these
        terms have been broken, the law requires it, or the service or others are at risk.
        Where practical, we will give notice.
      </p>

      <h2>Our rights</h2>
      <p>
        We own Outly, including its software and branding. These terms give you a limited,
        non-transferable right to use it while they apply.
      </p>

      <h2>Disclaimers</h2>
      <p>
        Outly is provided &ldquo;as is&rdquo; and &ldquo;as available&rdquo;. To the extent
        the law allows, we give no warranties, including that the service will be
        uninterrupted, that emails will reach the inbox, or that you will get a particular
        result. Open and delivery figures are estimates.
      </p>

      <h2>Liability</h2>
      <p>
        To the extent the law allows, we are not liable for indirect or consequential losses,
        or for lost profits, revenue, data or goodwill. Our total liability relating to Outly
        is limited to the amount you paid us for it in the 12 months before the claim. Nothing
        in these terms limits liability that cannot legally be limited.
      </p>
      <p>
        You agree to cover reasonable losses we suffer from third-party claims caused by your
        emails, your data or your breach of these terms.
      </p>

      <h2>Governing law</h2>
      <p>
        The laws of {LEGAL.governingLaw} govern these terms, and its courts will handle
        disputes, unless mandatory local law says otherwise.
      </p>

      <h2>Changes and contact</h2>
      <p>
        We may update these terms. We will post the new version here and notify account
        holders of significant changes. If you keep using Outly after a change takes effect,
        you accept it.
      </p>
      <p>Questions: {LEGAL.email}.</p>
    </LegalPage>
  );
}
