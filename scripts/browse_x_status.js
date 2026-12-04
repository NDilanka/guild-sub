// guild-sub: read the text and links of portal X posts that the day captures did not cover.
// Replace __HANDLE__ (the handle without @), __IDS__ (a JSON array of 4 to 6 status IDs), and __BATCH__ (a batch name).
// Run it with browse execute and any open tab. It writes x-status-<batch>.json in the browse file folder.
const HANDLE = "__HANDLE__";
const BATCH = "__BATCH__";
const ids = __IDS__;
const readPost = (sid) => {
  for (const art of document.querySelectorAll("article")) {
    const t = art.querySelector("time");
    if (!t) continue;
    const link = t.closest("a");
    const m = link ? (link.getAttribute("href") || "").match(/status\/(\d+)/) : null;
    if (!m || m[1] !== sid) continue;
    const user = art.querySelector('[data-testid="User-Name"]');
    const handle = ((user ? user.innerText : "").match(/@([A-Za-z0-9_]+)/) || [])[1] || "";
    const texts = [...art.querySelectorAll('[data-testid="tweetText"]')];
    const social = art.querySelector('[data-testid="socialContext"]');
    const links = texts.length ? [...texts[0].querySelectorAll("a[href]")].map(a => ({ href: a.getAttribute("href") || "", shown: a.innerText || "" })) : [];
    return {
      status_id: sid, created_at: t.getAttribute("datetime"), author_handle: handle,
      text: texts.length ? texts[0].innerText : "",
      is_reply: /Replying to/.test(art.innerText.slice(0, 300)),
      is_retweet: !!social && /reposted/i.test(social.innerText),
      is_quote: texts.length > 1,
      has_media: !!art.querySelector('[data-testid="tweetPhoto"], [data-testid="videoPlayer"], [data-testid="videoComponent"]'),
      has_video: !!art.querySelector('[data-testid="videoPlayer"], [data-testid="videoComponent"]'),
      links: links,
    };
  }
  return null;
};
const out = [];
const failed = [];
for (const id of ids) {
  try {
    await page.goto("https://x.com/" + HANDLE + "/status/" + id, { waitUntil: "domcontentloaded", timeout: 30000 });
    await page.waitForSelector("article", { timeout: 12000 });
    await page.waitForTimeout(1200);
    const rec = await page.evaluate(readPost, id);
    if (rec) out.push(rec); else failed.push(id);
  } catch (e) { failed.push(id); }
}
files.write("x-status-" + BATCH + ".json", JSON.stringify(out));
return { batch: BATCH, ok: out.length, failed: failed };
