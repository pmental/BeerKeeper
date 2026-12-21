// Browser check of the upload flows: CSV import from the account page and
// staging a restore from the admin page. Needs Node.js and Playwright.
// Usage: node uploads.js BASE_URL   (run by tests/test_browser.py)
const { chromium } = require("playwright");

(async () => {
  const base = process.argv[2];
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1200, height: 900 } });
  const pageErrors = [];
  page.on("pageerror", (e) => pageErrors.push(String(e)));
  const failures = [];
  const check = (name, ok, detail) => {
    console.log(`${ok ? "PASS" : "FAIL"} ${name}${ok ? "" : "  [" + detail + "]"}`);
    if (!ok) failures.push(name);
  };

  await page.goto(base + "/#/login");
  await page.evaluate(async () => {
    await fetch("/api/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: "uiadmin", email: "uiadmin@example.com", password: "password-123" }),
    });
  });
  await page.reload();

  await page.goto(base + "/#/account");
  await page.waitForSelector("#import-file");
  const importFile = async (name, buffer) => {
    await page.setInputFiles("#import-file", { name, mimeType: "text/csv", buffer });
    await page.waitForFunction(
      () => {
        const box = document.querySelector("#import-result");
        return box.innerText.trim() && !box.querySelector(".spinner");
      },
      null,
      { timeout: 30000 },
    );
    return (await page.innerText("#import-result")).replace(/\s+/g, " ").trim();
  };
  let text = await importFile("ok.csv", Buffer.from("brewery,beer,quantity\nUI Brewing,UI Stout,2\n"));
  check("cellar import through the page", /Imported 1 bottle/.test(text), text);
  text = await importFile("big.csv", Buffer.concat([Buffer.from("brewery,beer\n"), Buffer.alloc(Math.floor(10.5 * 1048576), "a,b\n")]));
  check("a file just over 10 MB names the limit", /File too large \(max 10 MB\)/.test(text), text);
  text = await importFile("huge.csv", Buffer.alloc(12 * 1048576, "a"));
  check("a much larger file says it's too large", /That file is too large/.test(text), text);
  text = await importFile("rows.csv", Buffer.from("brewery,beer\n" + "A,B\n".repeat(20001)));
  check("too many rows is explained", /more than 20,000 rows/.test(text), text);

  await page.goto(base + "/#/admin");
  await page.waitForSelector("#restore-file");
  const stage = async (buffer) => {
    await page.setInputFiles("#restore-file", { name: "backup.zip", mimeType: "application/zip", buffer });
    await page.click("#upload-restore-btn");
    await page.click("[data-confirm]");
    await page.waitForTimeout(1500);
    const error = await page.$eval("[data-restore-error]", (e) => (e.style.display !== "none" ? e.innerText : ""));
    const toasts = await page.evaluate(() => Array.from(document.querySelectorAll(".toast")).map((t) => t.innerText).join(" | "));
    return { error, toasts };
  };
  let result = await stage(Buffer.from("not a zip at all"));
  check("a bad backup shows the reason", /not a valid backup/.test(result.error), JSON.stringify(result));
  const backup = await page.evaluate(async () => {
    const bytes = new Uint8Array(await (await fetch("/api/admin/backup")).arrayBuffer());
    let s = "";
    for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return btoa(s);
  });
  result = await stage(Buffer.from(backup, "base64"));
  check("a good backup stages a restore", /Restore staged/.test(result.toasts) && !result.error, JSON.stringify(result));

  check("no script errors on the pages", pageErrors.length === 0, pageErrors.join("; "));
  await browser.close();
  process.exit(failures.length ? 1 : 0);
})();
