import type { Metadata } from "next";

import { LEGAL } from "../legal-details";
import { LegalPage } from "../legal-page";

export const metadata: Metadata = {
  title: "Privacy Policy",
  description: "What data Outly collects, how it uses Gmail and Microsoft data, and how to have data deleted.",
};

export default function PrivacyPage() {
  return (
    <LegalPage title="Privacy Policy">
      <p>
        Outly is an email outreach service operated by {LEGAL.company}, {LEGAL.address}{" "}
        (&ldquo;we&rdquo;, &ldquo;us&rdquo;). This policy explains what data Outly handles,
        why, who receives it, and how you can have it deleted.
      </p>
      <p>
        For account data, we decide how the data is used. For leads, campaigns and replies
        that a customer brings into a workspace, that customer decides, and we process the
        data on their behalf.
      </p>

      <h2>Data we handle</h2>
      <ul>
        <li>
          <strong>Account data:</strong> your name, email address, sign-in details,
          workspace and role.
        </li>
        <li>
          <strong>Lead data:</strong> what you add or import about the people you contact,
          such as name, email address, phone number, job title, company, location, LinkedIn
          URL and your own custom fields.
        </li>
        <li>
          <strong>Campaign data:</strong> your email content, attachments, templates,
          schedules, and sending results.
        </li>
        <li>
          <strong>Mailbox data:</strong> the address of each mailbox you connect, its access
          tokens or SMTP/IMAP credentials, and the replies and bounces described below.
        </li>
        <li>
          <strong>Recipient activity:</strong> replies, bounces, unsubscribes and, when open
          tracking is on, email opens. Opens are measured with a small image in the email. We
          store when it loaded, how often, and the type of email client or browser that
          loaded it.
        </li>
        <li>
          <strong>Technical data:</strong> server logs and audit records used to run and
          secure the service, which can include IP addresses.
        </li>
      </ul>

      <h2 id="google">Google user data</h2>
      <p>If you connect a Gmail mailbox, Outly asks for these permissions:</p>
      <ul>
        <li>
          <strong>Your email address,</strong> to identify the mailbox you connected.
        </li>
        <li>
          <strong>Send email (gmail.send),</strong> to send the campaign and test emails you
          set up.
        </li>
        <li>
          <strong>Read email (gmail.readonly),</strong> to find replies to your outreach and
          delivery failure notices, to read the identifiers of emails Outly sent, and to
          check whether a send succeeded.
        </li>
      </ul>
      <h3>What we read and what we store</h3>
      <p>
        Outly reads new messages in the inbox. On first connection, and if syncing has to
        restart, it also reads recent inbox messages, normally from the last 30 days. It
        compares each message with the emails Outly sent. Messages with no connection to your
        outreach are not saved.
      </p>
      <p>
        For messages from people you contacted through that mailbox, or in reply to emails
        Outly sent, we store the sender and recipients, subject, text, date and message
        identifiers. They appear in your workspace inbox, where members of your workspace can
        read them. For delivery failures, we store the bounce result and related details.
      </p>
      <h3>How we use and share it</h3>
      <p>
        We use Google user data only to provide the features above. We do not sell it, use it
        for advertising, or use it to develop, improve or train artificial intelligence
        models. We do not send Gmail inbox content to our AI provider.
      </p>
      <p>
        Our hosting and database providers store this data for us. If you turn on Google
        Sheets sync, Outly writes the results you select to the sheet you choose. That can
        include reply status and an excerpt of the reply, visible to anyone with access to
        that sheet.
      </p>
      <p>
        Our staff do not read your Gmail messages unless you give us permission for specific
        messages, it is necessary for security purposes such as investigating abuse, or the
        law requires it.
      </p>
      <p>
        Outly&rsquo;s use and transfer to any other app of information received from Google
        APIs will adhere to the{" "}
        <a href="https://developers.google.com/terms/api-services-user-data-policy">
          Google API Services User Data Policy
        </a>
        , including the Limited Use requirements.
      </p>
      <h3>Removing access</h3>
      <p>
        Disconnect the mailbox in Outly to delete its stored credentials. Outly also asks
        Google to revoke the access. You can remove access yourself at{" "}
        <a href="https://myaccount.google.com/permissions">
          myaccount.google.com/permissions
        </a>
        . Replies already saved stay in your workspace until they are deleted, as described
        under &ldquo;Keeping and deleting data&rdquo;.
      </p>

      <h2>Microsoft and other mailboxes</h2>
      <p>
        Outly uses Microsoft 365 and IMAP mailboxes for the same purposes: to send your
        emails and to find replies and bounces. The same limits on storage and use apply. To
        remove Outly&rsquo;s access on Microsoft&rsquo;s side, use your Microsoft account or
        ask your organisation&rsquo;s administrator.
      </p>

      <h2>AI features</h2>
      <p>
        If you use AI features, Outly sends OpenAI the text it needs to write your emails:
        your campaign objective, company details and reference emails, earlier emails in the
        sequence, the lead&rsquo;s name and professional details (such as company, job title,
        department, industry, location and experience), custom fields you have added, and
        text from public company websites. We leave out the lead&rsquo;s email address, phone
        number and LinkedIn URL fields, and filter out custom fields that look like contact
        or sensitive data. Please do not put sensitive information in custom fields.
      </p>

      <h2>How we use data</h2>
      <p>
        We use data to provide, secure and support Outly, send service emails such as
        invitations, prevent abuse, and meet legal obligations. Where the law requires a legal
        basis, we rely on our contract with you, our legitimate interests in running and
        protecting the service, your consent, or a legal obligation.
      </p>

      <h2>Who receives data</h2>
      <p>We do not sell personal data. We share it only with:</p>
      <ul>
        <li>Supabase, for our database, sign-in and file storage.</li>
        <li>Our server hosting provider.</li>
        <li>Google, Microsoft or your email provider, to send and receive your email.</li>
        <li>Google Sheets, if you turn on sync.</li>
        <li>OpenAI, if you use AI features.</li>
        <li>Resend, for service emails such as workspace invitations.</li>
        <li>Authorities or advisers, where the law requires it or to protect legal rights.</li>
        <li>A successor, if the business is sold or merged, subject to this policy.</li>
      </ul>
      <p>
        These providers may process data outside your country. Where the law requires it, we
        use appropriate safeguards for those transfers.
      </p>

      <h2>Keeping and deleting data</h2>
      <p>
        We keep workspace data until it is deleted. It is not deleted automatically after a
        set period.
      </p>
      <ul>
        <li>
          Workspace administrators can erase a lead&rsquo;s personal data, and delete archived
          campaigns and disconnected mailboxes with their saved messages.
        </li>
        <li>Workspace owners can delete the whole workspace and its data.</li>
        <li>
          To delete your account, or if you need help with any deletion, email {LEGAL.email}.
        </li>
      </ul>
      <p>
        If someone has opted out, their address stays on the workspace&rsquo;s suppression
        list even after their other data is erased, so that they are not contacted again.
        Limited audit records may also remain, and deleted data can stay in backups until
        those backups expire.
      </p>

      <h2>Security</h2>
      <p>
        Mailbox credentials are encrypted before they are stored. Connections to Outly use
        HTTPS, and access to workspace data is restricted by workspace and role. No system is
        completely secure, so please tell us at once if you suspect a problem.
      </p>

      <h2>Cookies</h2>
      <p>
        Outly uses cookies to keep you signed in, and browser storage to remember your
        selected workspace. It does not use advertising or analytics cookies.
      </p>

      <h2>If you received an email sent with Outly</h2>
      <p>
        The sender chose to contact you and controls your data. Use the unsubscribe link in
        the email to stop further campaign emails from that sender&rsquo;s workspace, or
        contact the sender. You can also email us at {LEGAL.email} and we will help pass on
        your request.
      </p>

      <h2>Your rights</h2>
      <p>
        Depending on where you live, you may have the right to access, correct, delete, export
        or object to the use of your personal data, and to complain to your data protection
        authority. Email {LEGAL.email} to make a request.
      </p>

      <h2>Children</h2>
      <p>Outly is a business service and is not intended for anyone under 18.</p>

      <h2>Changes and contact</h2>
      <p>
        We will post changes here and update the date above. If a change is significant, we
        will notify account holders. We will ask for your consent before using Google user
        data for a new purpose.
      </p>
      <p>
        Questions: {LEGAL.email}, or {LEGAL.company}, {LEGAL.address}.
      </p>
    </LegalPage>
  );
}
