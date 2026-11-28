// The crew reply file the command writes for every handoff, on a published flight handoff.
// Run against a local site with Playwright installed:
// node probe/test_crew_reply_browser.cjs http://127.0.0.1:8757
const assert = require("node:assert/strict");
const { mkdtemp, readFile, rm, writeFile } = require("node:fs/promises");
const { tmpdir } = require("node:os");
const { join } = require("node:path");
const { pathToFileURL } = require("node:url");
const { chromium } = require("playwright");

const origin = process.argv[2] ?? "http://127.0.0.1:8757";
const handoffUrl = new URL("/pages/flight/handoff-1.html", origin).href;

async function heading(page) {
  return (await page.locator("#heading").innerText()).trim();
}

async function pinOnSighting(page) {
  const handoff = JSON.parse(await page.locator("#handoff-data").textContent());
  const box = await page.locator("#frame").boundingBox();
  await page.locator("#frame").click({ position: {
    x: box.width * handoff.pin[0] / handoff.width, y: box.height * handoff.pin[1] / handoff.height } });
}

async function exchange(page, directory, width) {
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.goto(handoffUrl);
  assert.equal(await heading(page), "You’re on the boat crew");
  assert.ok(await page.locator("#ring").isHidden(), "the crew sees the frame unmarked");
  assert.ok(await page.locator("#unseen").isHidden());

  await page.getByRole("button", { name: "I see them" }).click();
  assert.equal(await heading(page), "Pin the person you see");
  assert.ok(await page.getByRole("button", { name: "Send reply and pin" }).isDisabled());
  await pinOnSighting(page);
  await page.getByRole("button", { name: "Send reply and pin" }).click();
  assert.equal(await heading(page), "What the drone operator gets back");
  assert.ok(await page.locator("#ring").isVisible());
  const result = await page.locator("#result").innerText();
  assert.match(result, /^The crew’s pin is \d pixels from your sighting, inside the detector’s box around it\.$/);
  assert.equal(await page.locator("#pins .pin").count(), 1);

  await page.getByLabel("Another cue for the crew").fill("Look just left of the boat wake.");
  await page.getByRole("button", { name: "Send cue to the crew" }).click();
  assert.equal(await heading(page), "The operator sent another cue");
  assert.match(await page.locator("#intro").innerText(), /Look just left of the boat wake/);
  await page.getByRole("button", { name: "I still don’t see them" }).click();
  assert.match(await page.locator("#result").innerText(), /unresolved/);
  assert.equal(await page.locator("#history li").count(), 3);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));

  // The crew saves the file and sends it back. The operator opens it offline.
  const [download] = await Promise.all([page.waitForEvent("download"),
    page.getByRole("button", { name: "Save for the operator" }).click()]);
  assert.equal(download.suggestedFilename(), "handoff-1-reply-3.html");
  const saved = join(directory, width + "-" + download.suggestedFilename());
  await download.saveAs(saved);
  const operator = await page.context().newPage();
  operator.on("pageerror", error => errors.push(error.message));
  await page.context().setOffline(true);
  await operator.goto(pathToFileURL(saved).href);
  assert.equal(await heading(operator), "What the drone operator gets back");
  assert.equal(await operator.locator("#history li").count(), 3);
  assert.match(await operator.locator("#result").innerText(), /unresolved/);
  assert.ok(await operator.locator("#frame img").evaluate(image => image.complete && image.naturalWidth > 0));
  await operator.getByLabel("Another cue for the crew").fill("Two fins, right of centre.");
  await operator.getByRole("button", { name: "Send cue to the crew" }).click();
  assert.equal(await heading(operator), "The operator sent another cue");
  await page.context().setOffline(false);

  // A file whose saved exchange is damaged starts over and says so.
  const html = await readFile(saved, "utf8");
  const damaged = join(directory, width + "-damaged.html");
  await writeFile(damaged, html.replace(/data-transcript="[^"]*"/, 'data-transcript="[{&quot;kind&quot;:&quot;seen&quot;}]"'));
  await operator.goto(pathToFileURL(damaged).href);
  assert.equal(await heading(operator), "You’re on the boat crew");
  assert.match(await operator.locator("#file-note").innerText(), /could not be read/);

  // The crew can place its pin from the keyboard.
  await page.goto(handoffUrl);
  await page.getByRole("button", { name: "I see them" }).click();
  await page.locator("#frame").focus();
  await page.keyboard.press("ArrowRight");
  assert.ok(await page.locator("#draft").isVisible());
  assert.ok(await page.getByRole("button", { name: "Send reply and pin" }).isEnabled());
  assert.deepEqual(errors, []);
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN });
  const directory = await mkdtemp(join(tmpdir(), "open-water-crew-reply-"));
  try {
    for (const [width, height, hasTouch] of [[1360, 920, false], [390, 844, true]]) {
      const context = await browser.newContext({ viewport: { width, height }, hasTouch, acceptDownloads: true });
      await exchange(await context.newPage(), directory, width);
      await context.close();
      console.log(width + " px: crew pin, operator reply, cue, unresolved, offline reopen and damaged file passed");
    }
  } finally {
    await browser.close();
    await rm(directory, { recursive: true, force: true });
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});

