/** Optional smoke test against a local Harbor demo. See SUBMISSION.md. */
const assert = require("node:assert/strict");
const { chromium } = require("playwright-core");

async function verifyOptions(browser, failed) {
  const page = await browser.newPage();
  page.setDefaultTimeout(6000);
  const other = failed === "tags" ? "collections" : "tags";
  const options = { collections: "#collection option:not([value=''])", tags: "#tag-options option" };
  const counts = { collections: 0, tags: 0 };
  page.on("request", request => {
    const name = new URL(request.url()).pathname.split("/").pop();
    if (Object.hasOwn(counts, name)) counts[name]++;
  });
  await page.route("**/api/" + failed, route => route.fulfill({ status: 500 }), { times: 1 });
  await page.goto("http://127.0.0.1:" + (process.env.KEEPSTACK_PORT || 8000));
  await page.click("#login-form button");
  const retry = "#retry-" + failed;
  await page.waitForSelector(retry);
  await page.waitForSelector("#grid .card");
  await page.waitForSelector(options[other], { state: "attached" });
  assert.equal(await page.locator(options[failed]).count(), 0);
  await page.click(retry);
  await page.waitForSelector(options[failed], { state: "attached" });
  assert.equal(await page.isVisible(retry), false);
  assert.equal(counts[other], 1);
  assert.equal(counts[failed], 2);
  await page.close();
}

(async () => {
  const browser = await chromium.launch({ channel: process.env.BROWSER_CHANNEL || "msedge" });
  try {
    await verifyOptions(browser, "collections");
    await verifyOptions(browser, "tags");
    console.log("Both independent filter retries passed.");
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
