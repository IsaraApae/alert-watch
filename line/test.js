// Self-check of Code.gs with Google's, GitHub's and AniList's answers made up: node line/test.js
const assert = require("assert"), crypto = require("crypto"), fs = require("fs"), vm = require("vm");
const files = { "urls.txt": "https://manga-lc.net/manga/reborn-rich/\nhttps://x.net/manga/%E0%B8%95/\n", "anime.txt": "# name | id\nBlue Box Season 2 | 1 | 2 | 1 | 0 | blue box\nRanma | 2\n" };
const props = { OWNER_ID: "me", WEBHOOK_KEY: "k", LINE_TOKEN: "t", GITHUB_TOKEN: "g" }, cached = {}, sent = [];
let last = 11, trips = 0;   // how many times it waits for an answer
const answer = (code, x) => ({ getResponseCode: () => code, getContentText: () => typeof x === "string" ? x : JSON.stringify(x) });
const show = (id, status) => ({ id, status, season: "FALL", seasonYear: 2026, format: "TV", coverImage: { large: "https://a.b/c.jpg" }, title: { english: "Show " + id } });
const g = {
  PropertiesService: { getScriptProperties: () => ({ getProperty: k => props[k] || null, setProperty: (k, v) => props[k] = v, deleteProperty: k => delete props[k] }) },
  CacheService: { getScriptCache: () => ({ get: k => cached[k] || null, put: (k, v) => cached[k] = v }) },
  LockService: { getScriptLock: () => ({ waitLock() {}, releaseLock() {} }) },
  ContentService: { MimeType: { JSON: 1 }, createTextOutput: t => ({ text: t, setMimeType() { return this; } }) },
  Utilities: { DigestAlgorithm: {}, Charset: {}, computeDigest: (a, t) => [...crypto.createHash("md5").update(t).digest()].map(b => b > 127 ? b - 256 : b), formatDate: () => "Tue",
    base64Decode: t => Buffer.from(t, "base64"), base64Encode: t => Buffer.from(t).toString("base64"), newBlob: b => ({ getDataAsString: () => b.toString() }) },
  UrlFetchApp: { fetchAll(all) { trips++; trips -= all.length; return all.map(r => this.fetch(r.url, r)); }, fetch(url, o = {}) {
    trips++;
    const f = Object.keys(files).find(f => url.includes("/contents/" + f));
    if (f && o.method === "put") { files[f] = Buffer.from(JSON.parse(o.payload).content, "base64").toString(); return answer(200, {}); }
    if (f) return answer(200, { sha: "s", content: Buffer.from(files[f]).toString("base64") });
    if (url.includes("anilist")) { const v = JSON.parse(o.payload).variables; return answer(200, { data: v.i ? { Media: show(v.i, "RELEASING") } : { Page: { media: v.s === "zzz" ? [] : [show(1, "RELEASING"), show(8, "FINISHED"), show(9, "NOT_YET_RELEASED")] } } }); }
    if (url.includes("library.json")) return answer(200, { manga: [{ url: "https://manga-lc.net/manga/reborn-rich/", name: "Reborn Rich", latest: "Chapter 2", open: "https://o" }] });
    if (url.includes("schedule.json")) return answer(200, { shows: [{ id: 1, name: "Blue Box Season 2", total: 12, episodes: [], old: { 1: "x", [last]: "y" } }], ended: [] });
    if (url.includes("api.line.me")) { sent.push(JSON.parse(o.payload).messages); return answer(200, {}); }
    return answer(404, "");
  } },
};
vm.createContext(g); vm.runInContext(fs.readFileSync(__dirname + "/Code.gs", "utf8"), g);
const post = (body, key = "k") => g.doPost({ postData: { contents: JSON.stringify(body) }, parameter: { key } }).text;
const line = (ev, user = "me", key) => { sent.length = 0; post({ events: [{ replyToken: "r", source: { userId: user }, ...ev }] }, key); return sent[0]; };
const say = (text, user, key) => line({ type: "message", message: { type: "text", text } }, user, key), press = data => line({ type: "postback", postback: { data } });
const site = body => JSON.parse(post({ site: 1, ...body }, null)), before = { ...files }, buttons = m => m[0].contents.contents.map(b => b.footer && b.footer.contents[0].action.data);

assert(!say("list", "someone else") && !say("list", "me", "wrong key"));   // only the owner, only through LINE
assert.deepEqual(buttons(say("blue box")), ["del 1", "add 9", undefined]);   // on the list, addable, finished
assert(say("zzz")[0].text.includes("Couldn't find") && say("help")[0].text.includes("Send an anime"));
press("add 9"); assert(files["anime.txt"].endsWith("Ranma | 2\nShow 9 | 9\n"));
files["anime.txt"] = files["anime.txt"].replace("Show 9 | 9", "Show 9 | 9 | 0 | 0 | 0 | show");   // the watcher filled it in
say("undo"); assert.deepEqual(files, before); assert(say("undo")[0].text.includes("nothing to undo"));
assert(!press("close"));   // Close gets no answer
trips = 0; const all = say("list"); assert.equal(trips, 2);   // everything at once, then the reply
 assert.equal(all.length, 2); const removes = m => [...JSON.stringify(m).matchAll(/"data":"(del [^"]+)"/g)].map(x => x[1]);
assert(all[1].quickReply); assert.deepEqual(removes(all[0]), ["del 1", "del 2"]);
last = 12; assert.deepEqual(removes(say("list")[0]), ["del 2"]); last = 11;   // its last episode is out: not listed
press(removes(all[1])[1]); assert.equal(files["urls.txt"], "https://manga-lc.net/manga/reborn-rich/\n");
press("undo"); assert.deepEqual(files, before);
say("remove reborn rich"); assert(!files["urls.txt"].includes("reborn")); say("undo"); assert.deepEqual(files, before);
say("remove blue"); assert(!files["anime.txt"].includes("Blue Box")); say("undo"); assert.deepEqual(files, before);
say("https://manga-lc.net/manga/new/"); assert(files["urls.txt"].endsWith("/new/\n")); say("undo"); assert.deepEqual(files, before);

assert(!site({ pass: "", action: "remove", id: 1 }).ok);   // no passcode set: the website can do nothing
props.SITE_PASSCODE = "correct horse";
assert(site({ pass: "correct horse", action: "check" }).ok && site({ action: "remove", id: 1 }).wrong); assert.deepEqual(files, before);
assert.equal(site({ pass: "correct horse", action: "remove", id: 1 }).name, "Blue Box Season 2"); assert(!files["anime.txt"].includes("Blue Box"));
assert(site({ pass: "correct horse", action: "undo" }).ok); assert.deepEqual(files, before);
assert.equal(site({ pass: "correct horse", action: "remove", id: [2, 1, 77] }).name, "2 shows"); assert.equal(files["anime.txt"], "# name | id\n");   // several at once, one Undo
assert.equal(site({ pass: "correct horse", action: "undo" }).name, "2 shows"); assert.deepEqual(files, before);
assert(!site({ pass: "correct horse", action: "add", id: [9, 8] }).ok); assert.deepEqual(files, before);
assert.equal(site({ pass: "correct horse", action: "add", id: 9 }).name, "Show 9"); site({ pass: "correct horse", action: "undo" }); assert.deepEqual(files, before);
files["thai_times.txt"] = "# id | where\n1 | Muse Thailand | Sun | 01:00\n";
const platform = (id, platform) => site({ pass: "correct horse", action: "platform", id, platform }).ok, times = files["thai_times.txt"];
assert(platform(1, "Muse Thailand") && files["thai_times.txt"] === times);   // the same one: its time stays
assert(platform(2, "Netflix") && files["thai_times.txt"] === times + "2 | Netflix | - | -\n");
assert(platform(2, "") && files["thai_times.txt"] === times && !platform(2, "x | y") && files["thai_times.txt"] === times);
assert(platform(1, "Disney+") && files["thai_times.txt"] === "# id | where\n1 | Disney+ | - | -\n");
const time = x => site({ pass: "correct horse", action: "time", id: 1, platform: "Muse Thailand", day: "Mon", time: "22:30", ...x }).ok;
assert(time({ early: 1 }) && files["thai_times.txt"] === "# id | where\n1 | Muse Thailand | Mon | 22:30 | 1\n");
assert(time({ day: "Tue" }) && files["thai_times.txt"] === "# id | where\n1 | Muse Thailand | Tue | 22:30\n");
assert(!time({ time: "25:00" }) && !time({ day: "x\n2" }) && !time({ early: -1 }) && !time({ platform: "" })); delete files["thai_times.txt"];
for (let i = 0; i < 9; i++) assert(site({ pass: "guess" + i, action: "check" }).wrong);
assert(!site({ pass: "correct horse", action: "check" }).ok);   // 10 wrong: locked, even for the right one
console.log("ok");
