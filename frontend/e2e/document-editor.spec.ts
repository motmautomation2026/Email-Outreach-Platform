import { readFileSync } from "node:fs";
import path from "node:path";

import { expect, test, type BrowserContext, type Page } from "@playwright/test";

// I-100 / ADR-0029: the document email editor in a real browser (Chromium's own
// editing: typing, bold, insertHTML, Enter), against the stateful mock in
// e2e/mock-api ("editor" scenario: a paused campaign whose unsent step 2 holds
// the Stancor fixture as an HTML step). No database, mailbox or email.
//
//   E2E_NEW_EMAIL_EDITOR=true npx playwright test e2e/document-editor.spec.ts

test.skip(process.env.E2E_NEW_EMAIL_EDITOR !== "true", "needs E2E_NEW_EMAIL_EDITOR=true");
// Firefox and Safari keep the existing editor (lib/feature-flags.ts, I-101).
test.skip(({ browserName }) => browserName !== "chromium", "the document editor is Chromium-only");

const MOCK = `http://127.0.0.1:${process.env.MOCK_API_PORT ?? 4010}`;
const WORKSPACE = "11111111-1111-4111-8111-111111111111";
const CAMPAIGN = "33333333-3333-4333-8333-333333333333";
const STEP2 = "a0000000-0000-4000-8000-000000000003";
const STANCOR = readFileSync(
  path.resolve(__dirname, "../../tests/fixtures/email-editor/stancor-two-column.html"),
  "utf8",
);

function base64Url(value: string): string {
  return Buffer.from(value, "utf8").toString("base64url");
}

async function signIn(context: BrowserContext) {
  const jwt = [
    base64Url(JSON.stringify({ alg: "none", typ: "JWT" })),
    base64Url(
      JSON.stringify({ sub: "22222222-2222-4222-8222-222222222222", role: "authenticated", aud: "authenticated", exp: 4_102_444_800 }),
    ),
    "signature",
  ].join(".");
  const session = {
    access_token: jwt,
    refresh_token: "refresh",
    token_type: "bearer",
    expires_in: 3_600_000,
    expires_at: 4_102_444_800,
    user: {
      id: "22222222-2222-4222-8222-222222222222",
      aud: "authenticated",
      role: "authenticated",
      email: "manager@example.test",
      app_metadata: {},
      user_metadata: {},
      created_at: "2026-01-01T00:00:00Z",
    },
  };
  await context.addCookies([
    { name: "sb-127-auth-token", value: `base64-${base64Url(JSON.stringify(session))}`, domain: "127.0.0.1", path: "/" },
  ]);
  await context.addInitScript((id) => window.localStorage.setItem("active-workspace-id", id), WORKSPACE);
}

type SavedStep = { email_body_html: string; email_editor_mode: string };

async function lastSavedBody(): Promise<SavedStep> {
  const requests = (await (await fetch(`${MOCK}/__requests`)).json()) as { method: string; path: string; body: SavedStep }[];
  const patch = requests.filter((r) => r.method === "PATCH" && r.path.includes(`/sequence/steps/${STEP2}`)).at(-1);
  if (!patch) throw new Error("no PATCH of step 2 was sent");
  return patch.body;
}

async function openStep2(page: Page) {
  await page.goto(`/app/campaigns/${CAMPAIGN}/sequence`);
  await page.getByRole("article", { name: "Step 2: Email" }).getByRole("button", { name: /edit/i }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.frameLocator('iframe[title="Email body"]').locator("body")).toContainText("Worth a short call");
  return dialog;
}

async function save(dialog: ReturnType<Page["getByRole"]>) {
  await dialog.getByRole("button", { name: /^save$/i }).click();
  await expect(dialog).toBeHidden();
}

function features(page: Page, html: string) {
  return page.evaluate((h) => {
    const d = new DOMParser().parseFromString(h, "text/html");
    const q = (s: string) => d.querySelectorAll(s).length;
    return { table: q("table"), td: q("td"), img: q("img"), a: q("a[href]"), style: q("[style]"), font: q("font"), cls: q("[class]") };
  }, html);
}

test.beforeEach(async ({ context }) => {
  await signIn(context);
  await fetch(`${MOCK}/__reset`, { method: "POST", body: JSON.stringify({ scenario: "editor" }) });
});

test("opening and closing changes nothing; typing changes only the typed text", async ({ page }) => {
  const dialog = await openStep2(page);
  await expect(dialog.getByRole("button", { name: /^save$/i })).toBeDisabled();
  await expect(dialog.getByRole("button", { name: /edit html source|switch to visual|edit text/i })).toHaveCount(0);

  const body = dialog.frameLocator('iframe[title="Email body"]');
  await body.getByText("Worth a short call this week?").click();
  await page.keyboard.press("End");
  await page.keyboard.type(" Or next?");
  await save(dialog);
  const saved = await lastSavedBody();
  expect(saved.email_editor_mode).toBe("HTML");
  const expected = (space: string) =>
    STANCOR.replace("Worth a short call this week?", `Worth a short call this week?${space}Or next?`);
  expect([expected(" "), expected("&nbsp;")]).toContain(saved.email_body_html);
});

test("bold, a button and an Instantly paste keep every table, style and link", async ({ page }) => {
  const dialog = await openStep2(page);
  const body = dialog.frameLocator('iframe[title="Email body"]');
  await body.getByText(/structural steel sections/).dblclick({ position: { x: 5, y: 5 } });
  await dialog.getByRole("button", { name: "Text formatting" }).click();
  await page.getByRole("button", { name: "Bold" }).click();
  await page.keyboard.press("Escape");

  await body.getByText("Worth a short call this week?").click();
  await page.keyboard.press("End");
  await dialog.getByRole("button", { name: "Button", exact: true }).click();
  await page.getByLabel("Button text").fill("Book a call");
  await page.getByLabel("Button link").fill("example.com/book");
  await page.getByRole("button", { name: "Insert button" }).click();

  // Paste HTML copied from Instantly (real ClipboardEvent with a DataTransfer).
  await body.getByText("Kind regards,").click();
  await page.keyboard.press("End");
  await page.evaluate(() => {
    const frame = document.querySelector<HTMLIFrameElement>('iframe[title="Email body"]')!;
    const data = new DataTransfer();
    data.setData("text/html", "<!--StartFragment--> <b>{{firstName}}</b> of {{companyName}}<!--EndFragment-->");
    frame.contentDocument!.body.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
  });
  await save(dialog);

  const saved = (await lastSavedBody()).email_body_html;
  expect(saved).toMatch(/<b>We ?<\/b>/); // the bolded word
  // Inserted exactly as written (no style rewriting by the browser).
  expect(saved).toContain(
    'style="display:inline-block;padding:12px 24px;font-family:Arial,Helvetica,sans-serif;font-size:16px;font-weight:bold;line-height:20px;color:#ffffff;text-decoration:none;border-radius:6px;background-color:#2563eb;"',
  );
  expect(saved).toContain("<!--[if mso]><v:roundrect");
  expect(saved).toContain('href="https://example.com/book"');
  expect(saved).toContain("<b>{{first_name}}</b> of {{company}}");
  const before = await features(page, STANCOR);
  const after = await features(page, saved);
  // The button adds one table and cell, a link and styled elements; nothing is lost.
  expect(after.table).toBe(before.table + 1);
  expect(after.td).toBe(before.td + 1);
  expect(after.a).toBe(before.a + 1);
  expect(after.img).toBe(before.img);
  expect(after.font).toBe(before.font);
  expect(after.cls).toBeGreaterThanOrEqual(before.cls);
  expect(after.style).toBeGreaterThan(before.style);
});

test("Enter makes <p> lines and blank lines are <p><br></p> (I-83)", async ({ page }) => {
  const dialog = await openStep2(page);
  await dialog.getByRole("button", { name: "Code view" }).click();
  await dialog.getByLabel("HTML source").fill("");
  await dialog.getByRole("button", { name: "Back to the editor" }).click();
  await dialog.frameLocator('iframe[title="Email body"]').locator("body").click();
  await page.keyboard.type("Line one");
  await page.keyboard.press("Enter");
  await page.keyboard.press("Enter");
  await page.keyboard.type("Line two");
  await save(dialog);
  expect((await lastSavedBody()).email_body_html).toBe("<p>Line one</p><p><br></p><p>Line two</p>");
});

test("typing into an empty body starts on the placeholder's line and saves no extra block", async ({ page }) => {
  const dialog = await openStep2(page);
  await dialog.getByRole("button", { name: "Code view" }).click();
  await dialog.getByLabel("HTML source").fill("");
  await dialog.getByRole("button", { name: "Back to the editor" }).click();
  const hint = dialog.getByText("Write your email…");
  await expect(hint).toBeVisible();
  const hintTop = (await hint.boundingBox())!.y;
  await dialog.frameLocator('iframe[title="Email body"]').locator("body").click();
  await page.keyboard.type("Hello");
  await expect(hint).toBeHidden();
  // Where the typed line is, in page coordinates (measured from the parent:
  // the sandboxed frame runs no scripts).
  const textTop = await page.evaluate(() => {
    const frame = document.querySelector<HTMLIFrameElement>('iframe[title="Email body"]')!;
    const d = frame.contentDocument!;
    const range = d.createRange();
    range.selectNodeContents(d.body);
    return frame.getBoundingClientRect().top + range.getClientRects()[0].top;
  });
  expect(Math.abs(textTop - hintTop)).toBeLessThan(6);
  // Cleared, the placeholder comes back; typed again, it is the only line.
  await page.keyboard.press("ControlOrMeta+a");
  await page.keyboard.press("Backspace");
  await expect(hint).toBeVisible();
  await page.keyboard.type("Hello");
  await save(dialog);
  expect((await lastSavedBody()).email_body_html).toBe("<p>Hello</p>");
});

const SPACING = {
  fragment:
    '<p></p><p> </p><h2 class="m">Offer</h2><p class="m">One</p><p></p><p class="m">Two</p><p><br></p><p>&nbsp;</p>' +
    '<div class="m">Three</div><div></div><div class="m">Four</div><p style="margin:0;font-size:20px"></p><p class="m">Five</p>',
  document:
    '<!DOCTYPE html><html><head><style>body{margin:30px;font:18px/2 Georgia}p{margin:0 0 5px}</style></head><body>' +
    '<p class="m">One</p><p></p><p class="m">Two</p><p> </p><div class="m">Three</div></body></html>',
};
for (const [name, html] of Object.entries(SPACING)) {
  test(`the editor and the preview space blank lines the same (${name}, I-103)`, async ({ page }) => {
    const dialog = await openStep2(page);
    await dialog.getByRole("button", { name: "Code view" }).click();
    await dialog.getByLabel("HTML source").fill(html);
    await dialog.getByRole("button", { name: "Back to the editor" }).click();
    await dialog.getByRole("button", { name: "Preview", exact: true }).click();
    const boxes = async (title: string) => {
      const frame = dialog.locator(`iframe[title="${title}"]`);
      const marks = dialog.frameLocator(`iframe[title="${title}"]`).locator(".m");
      await expect(marks.last()).toBeVisible();
      const top = (await frame.boundingBox())!.y;
      const out: number[][] = [];
      for (const mark of await marks.all()) {
        const box = (await mark.boundingBox())!;
        out.push([box.y - top, box.height].map((n) => Math.round(n * 10) / 10));
      }
      return out;
    };
    const editor = await boxes("Email body");
    expect(editor.length).toBeGreaterThan(2);
    await expect(async () => expect(await boxes("Email preview")).toEqual(editor)).toPass({ timeout: 10_000 });
  });
}

test("select all and paste replaces the text without leaving empty lines (I-103)", async ({ page }) => {
  const dialog = await openStep2(page);
  await dialog.getByRole("button", { name: "Code view" }).click();
  await dialog.getByLabel("HTML source").fill("<p>One</p><p>Two</p><p>Three</p>");
  await dialog.getByRole("button", { name: "Back to the editor" }).click();
  await dialog.frameLocator('iframe[title="Email body"]').getByText("Two").click();
  await page.keyboard.press("ControlOrMeta+a");
  await page.evaluate(() => {
    const frame = document.querySelector<HTMLIFrameElement>('iframe[title="Email body"]')!;
    const data = new DataTransfer();
    data.setData("text/html", "<!--StartFragment--><div>Dear Sam ,</div><p></p><div>Bye</div><!--EndFragment-->");
    frame.contentDocument!.body.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
  });
  await save(dialog);
  expect((await lastSavedBody()).email_body_html).toBe("<div>Dear Sam ,</div><p></p><div>Bye</div>");
});

test("typing in a 50 KB email stays fast", async ({ page }) => {
  const dialog = await openStep2(page);
  let large = "";
  while (large.length < 50 * 1024) large += STANCOR;
  await dialog.getByRole("button", { name: "Code view" }).click();
  await dialog.getByLabel("HTML source").fill(large);
  await dialog.getByRole("button", { name: "Back to the editor" }).click();
  const body = dialog.frameLocator('iframe[title="Email body"]');
  await body.getByText("Worth a short call this week?").nth(10).click();
  // From the parent page: the sandboxed frame runs no scripts of its own
  // (listeners made in its realm never fire), the editor's come from here too.
  await page.evaluate(() => {
    const w = window as unknown as { __lat: number[] };
    w.__lat = [];
    const frame = document.querySelector<HTMLIFrameElement>('iframe[title="Email body"]')!;
    frame.contentDocument!.addEventListener(
      "keydown",
      () => {
        const t = performance.now();
        requestAnimationFrame(() => setTimeout(() => w.__lat.push(performance.now() - t), 0));
      },
      true,
    );
  });
  for (const ch of "steady typing check ".repeat(2)) {
    await page.keyboard.type(ch);
    await page.waitForTimeout(25);
  }
  await page.waitForTimeout(600); // the save after typing stops
  await expect(body.getByText("steady typing check steady typing check", { exact: false })).toBeVisible();
  const lat = await page.evaluate(() => (window as unknown as { __lat: number[] }).__lat.sort((a, b) => a - b));
  expect(lat.length).toBeGreaterThan(30);
  const pick = (q: number) => lat[Math.min(lat.length - 1, Math.floor(q * lat.length))];
  console.log(`50 KB typing: n=${lat.length} median=${pick(0.5).toFixed(1)}ms p95=${pick(0.95).toFixed(1)}ms max=${lat.at(-1)!.toFixed(1)}ms`);
  expect(pick(0.95)).toBeLessThan(50);
});

test("nothing in an email runs in the editor, and edits are still seen", async ({ page }) => {
  const dialog = await openStep2(page);
  await dialog.getByRole("button", { name: "Code view" }).click();
  await dialog.getByLabel("HTML source").fill(
    '<html><head><script>parent.__ran = "head script"</script></head><body>' +
      '<p>Safe text</p><img src="x:" onerror="parent.__ran = \'onerror\'">' +
      '<svg onload="parent.__ran = \'onload\'"></svg><script>parent.__ran = "body script"</script>' +
      "</body></html>",
  );
  await dialog.getByRole("button", { name: "Back to the editor" }).click();
  const body = dialog.frameLocator('iframe[title="Email body"]');
  await body.getByText("Safe text").click();
  await page.keyboard.press("End");
  await page.keyboard.type(" edited");
  await page.waitForTimeout(500);
  expect(await page.evaluate(() => (window as unknown as { __ran?: string }).__ran)).toBeUndefined();
  await save(dialog);
  const saved = (await lastSavedBody()).email_body_html;
  expect(saved).toContain("<p>Safe text edited</p>");
  expect(saved).toContain("<head><script>"); // kept as written; the server sanitizer is the cleaner
});

// I-107. A 300x100 picture; the block style is the one inserted images get.
const LOGO =
  `<p>Above</p><p><img src="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='300' height='100'%3E%3Crect width='300' height='100' fill='red'/%3E%3C/svg%3E" ` +
  `alt="dirak logo.png" width="600" style="display:block;max-width:100%;height:auto;border:0"></p><p>Below</p>`;

async function openLogo(page: Page) {
  const dialog = await openStep2(page);
  await dialog.getByRole("button", { name: "Code view" }).click();
  await dialog.getByLabel("HTML source").fill(LOGO);
  await dialog.getByRole("button", { name: "Back to the editor" }).click();
  const img = dialog.frameLocator('iframe[title="Email body"]').locator("img");
  await img.click();
  return { dialog, img };
}

const savedWidth = async () => Number(/<img[^>]* width="(\d+)"/.exec((await lastSavedBody()).email_body_html)?.[1]);

test("an image resized with the handle keeps its size: save, reopen, preview (I-107)", async ({ page }) => {
  const { dialog, img } = await openLogo(page);
  const start = (await img.boundingBox())!.width;
  const grip = (await dialog.getByTitle("Drag to resize").boundingBox())!;
  const x = grip.x + grip.width / 2;
  const y = grip.y + grip.height / 2;
  // Real mouse events over CDP: page.mouse hangs when it drags over a frame
  // that runs no scripts.
  const cdp = await page.context().newCDPSession(page);
  const mouse = (type: "mousePressed" | "mouseMoved" | "mouseReleased", dx: number, dy: number) =>
    cdp.send("Input.dispatchMouseEvent", {
      type, x: x + dx, y: y + dy, button: "left", buttons: type === "mouseReleased" ? 0 : 1, clickCount: 1,
    });
  await mouse("mousePressed", 0, 0);
  // Fast, like a hand: the pointer leaves the handle and is over the email.
  await mouse("mouseMoved", -5, 0);
  await mouse("mouseMoved", -150, -40);
  await mouse("mouseMoved", -300, -80);
  await mouse("mouseReleased", -300, -80);
  const width = Math.round(start - 300);
  expect(Math.abs((await img.boundingBox())!.width - width)).toBeLessThanOrEqual(1);
  await save(dialog); // the pointer crosses the page on its way to Save
  expect(Math.abs((await savedWidth()) - width)).toBeLessThanOrEqual(1);
  const saved = (await lastSavedBody()).email_body_html;
  expect(saved).toBe(LOGO.replace('width="600"', `width="${await savedWidth()}"`));

  await page.getByRole("article", { name: "Step 2: Email" }).getByRole("button", { name: /edit/i }).click();
  const again = page.getByRole("dialog");
  await again.getByRole("button", { name: "Preview", exact: true }).click();
  for (const title of ["Email body", "Email preview"]) {
    const box = async () => (await again.frameLocator(`iframe[title="${title}"]`).locator("img").boundingBox())?.width;
    await expect.poll(box).toBe(await savedWidth());
  }
});

test("image size presets and a typed width are saved, in proportion (I-107)", async ({ page }) => {
  const { dialog, img } = await openLogo(page);
  const sizes = dialog.getByRole("group", { name: "Image size" });
  for (const [name, width] of [["Small", 150], ["Original", 300], ["Medium", 300], ["Small", 150]] as const) {
    await sizes.getByRole("button", { name }).click();
    const box = (await img.boundingBox())!;
    expect([Math.round(box.width), Math.round(box.height)]).toEqual([width, width / 3]);
  }
  // Typed, then straight to Save without Enter.
  await sizes.getByLabel("Width in pixels").fill("210");
  await save(dialog);
  expect((await lastSavedBody()).email_body_html).toBe(LOGO.replace('width="600"', 'width="210"'));
});
