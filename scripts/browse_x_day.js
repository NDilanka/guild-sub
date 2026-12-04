// guild-sub: capture one day of the member's X search results.
// Replace __HANDLE__ (the handle without @) and __DAY__ (YYYY-MM-DD) before running, with browse execute and the search tab.
// Each call stops after about 60 s. Run it again while the result says "done": false.
const HANDLE = "__HANDLE__";
const DAY = "__DAY__";
const nextDay = new Date(Date.parse(DAY + "T00:00:00Z") + 86400000).toISOString().slice(0, 10);
if (state.cur !== DAY) {
  state.cur = DAY; state.posts = {}; state.stale = 0; state.rounds = 0; state.done = false; state.empty = false; state.reloads = 0;
  await page.goto("https://x.com/search?q=" + encodeURIComponent("from:" + HANDLE + " since:" + DAY + " until:" + nextDay) + "&src=typed_query&f=live", { waitUntil: "domcontentloaded", timeout: 30000 });
  await page.waitForTimeout(4000);
}
const hasArticles = await page.evaluate(() => document.querySelectorAll("article").length);
if (hasArticles === 0) {
  state.reloads += 1;
  if (state.reloads > 4) { state.done = true; state.empty = true; }
  else { await page.waitForTimeout(12000); await page.reload({ waitUntil: "domcontentloaded", timeout: 30000 }); await page.waitForTimeout(5000); }
  return { day: DAY, posts: Object.keys(state.posts).length, rounds: state.rounds, done: state.done, empty: state.empty, reloads: state.reloads };
}
const extract = (who) => {
  const out = [];
  for (const art of document.querySelectorAll("article")) {
    const t = art.querySelector("time");
    if (!t) continue;
    const link = t.closest("a");
    const m = link ? (link.getAttribute("href") || "").match(/status\/(\d+)/) : null;
    if (!m) continue;
    const user = art.querySelector('[data-testid="User-Name"]');
    const handle = ((user ? user.innerText : "").match(/@([A-Za-z0-9_]+)/) || [])[1] || "";
    if (handle.toLowerCase() !== who.toLowerCase()) continue;
    const texts = [...art.querySelectorAll('[data-testid="tweetText"]')];
    const social = art.querySelector('[data-testid="socialContext"]');
    const links = texts.length ? [...texts[0].querySelectorAll("a[href]")].map(a => ({ href: a.getAttribute("href") || "", shown: a.innerText || "" })) : [];
    out.push({
      status_id: m[1], created_at: t.getAttribute("datetime"), author_handle: handle,
      text: texts.length ? texts[0].innerText : "",
      is_reply: /Replying to/.test(art.innerText.slice(0, 300)),
      is_retweet: !!social && /reposted/i.test(social.innerText),
      is_quote: texts.length > 1,
      has_media: !!art.querySelector('[data-testid="tweetPhoto"], [data-testid="videoPlayer"], [data-testid="videoComponent"]'),
      has_video: !!art.querySelector('[data-testid="videoPlayer"], [data-testid="videoComponent"]'),
      links: links,
    });
  }
  return out;
};
for (let r = 0; r < 20 && !state.done; r++) {
  const batch = await page.evaluate(extract, HANDLE);
  const before = Object.keys(state.posts).length;
  for (const p of batch) if (!state.posts[p.status_id]) state.posts[p.status_id] = p;
  const added = Object.keys(state.posts).length - before;
  state.rounds += 1;
  state.stale = added === 0 ? state.stale + 1 : 0;
  if (state.stale >= 8) state.done = true;
  await page.evaluate(() => window.scrollBy(0, 600));
  await page.waitForTimeout(800);
}
// An empty day after retries is not written, so an earlier good capture of that day is never replaced.
if (state.done && !state.empty) files.write("guild-x-day-" + DAY + ".json", JSON.stringify(Object.values(state.posts)));
return { day: DAY, posts: Object.keys(state.posts).length, rounds: state.rounds, done: state.done, empty: state.empty, reloads: state.reloads };
