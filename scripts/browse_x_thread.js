// guild-sub: read the member's own posts on each post page (the post, its author replies, and their links).
// Replace __HANDLE__ (the handle without @) and __IDS__ (a JSON array of 4 to 6 status IDs) before running.
// Run it with browse execute and any open tab. It returns the records; save them as x-thread-links.json (see scripts/scan_x_browser.md).
const HANDLE = "__HANDLE__";
const ids = __IDS__;
const readPage = (handle) => {
  let root = null;
  const posts = [];
  for (const art of document.querySelectorAll("article")) {
    const t = art.querySelector("time");
    if (!t) continue;
    const link = t.closest("a");
    const m = link ? (link.getAttribute("href") || "").match(/status\/(\d+)/) : null;
    if (!m) continue;
    if (!root) root = m[1];
    const user = art.querySelector('[data-testid="User-Name"]');
    const author = ((user ? user.innerText : "").match(/@([A-Za-z0-9_]+)/) || [])[1] || "";
    if (author.toLowerCase() !== handle.toLowerCase()) continue;
    const texts = [...art.querySelectorAll('[data-testid="tweetText"]')];
    const links = texts.length ? [...texts[0].querySelectorAll("a[href]")]
      .map(a => a.getAttribute("href") || "")
      .filter(h => /^https:\/\//.test(h) && !/^https:\/\/(x|twitter)\.com\//.test(h) && !/pic\.twitter\.com/.test(h)) : [];
    posts.push({ status_id: m[1], is_reply: /Replying to/.test(art.innerText.slice(0, 300)), links: links });
  }
  return { root: root, posts: posts };
};
const out = [];
const failed = [];
for (const id of ids) {
  try {
    await page.goto("https://x.com/" + HANDLE + "/status/" + id, { waitUntil: "domcontentloaded", timeout: 30000 });
    await page.waitForSelector("article", { timeout: 12000 });
    await page.waitForTimeout(1500);
    const rec = await page.evaluate(readPage, HANDLE);
    if (!rec.posts.length) { failed.push(id); continue; }
    for (const p of rec.posts) out.push({ status_id: p.status_id, conversation_id: rec.root, is_reply: p.is_reply, links: p.links, page: id });
  } catch (e) { failed.push(id); }
}
return { checked: ids.length, posts: out, failed: failed };
