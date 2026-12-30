// Alert Watch commands: add or remove series by messaging your Alert Watch LINE account, or on the anime website.
// LINE sends each message to this script (its web-app address is the LINE webhook). The script edits
// urls.txt / anime.txt in the alert-watch GitHub repository and replies; the watcher picks the change up
// at its next check. Settings live in Project Settings -> Script Properties:
//   LINE_TOKEN    channel access token from the LINE Developers console
//   GITHUB_TOKEN  fine-grained token for IsaraApae/alert-watch with Contents: Read and write
//   OWNER_ID      your LINE user ID, so only you can use the commands (message Alert Watch once to see it)
//   WEBHOOK_KEY   optional, a long random string; once set, the LINE webhook URL must end in ?key=<it>. Apps Script
//                 can't read LINE's signature header, so this is what shows a request comes from LINE: without it,
//                 anyone who learned this script's address and your OWNER_ID could send it commands.
//   SITE_PASSCODE optional, 8 characters or more: lets the anime website's Shows tab add and remove anime with it

const REPO = "IsaraApae/alert-watch";
const BRANCH = "main";
const KNOWN_SITES = ["manga-lc.net", "comicgo.to", "black-manga.com", "speed-manga.net", "slow-manga.net", "webtoons.com"];
const HELP = [
  "Send an anime's title, then tap Add on its card.",
  "Send a manga or Webtoon link to add that series.",
  "",
  "list  -  your manga and the anime still airing, each with a Remove button",
  "undo  -  take back the last add or remove",
  "thai <Thai name>  -  the Thai name of the anime you added last, so Thai-sub YouTube links work",
  "remove <name>  -  stop tracking (part of the name or link is enough)",
].join("\n");

function doPost(e) {
  const props = PropertiesService.getScriptProperties();
  const body = JSON.parse(e.postData.contents);
  if (body.site) return ContentService.createTextOutput(JSON.stringify(fromSite(body, props))).setMimeType(ContentService.MimeType.JSON);
  const key = props.getProperty("WEBHOOK_KEY");
  if (key && (e.parameter || {}).key !== key) return ContentService.createTextOutput("ok");  // not from LINE's webhook: ignored
  for (const ev of body.events || []) {
    const tapped = ev.type === "postback";  // a card's Add or Remove button
    if (tapped && ev.postback.data === "close") continue;  // the Close shortcut: LINE hides them itself when one is tapped, so there's nothing to say
    if (!tapped && (ev.type !== "message" || ev.message.type !== "text")) continue;
    const owner = props.getProperty("OWNER_ID");
    const uid = ev.source && ev.source.userId;
    let answer;
    if (!owner) {
      answer = `Your LINE ID is:\n${uid}\n\nAdd it in the script's Script Properties as OWNER_ID, then send "help".`;
    } else if (uid !== owner) {
      continue;  // anyone else who messages Alert Watch is ignored
    } else {
      try {
        answer = locked(() => tapped ? tap(ev.postback.data) : handle(ev.message.text.trim()));
      } catch (err) {
        answer = "That didn't work: " + err.message;
      }
    }
    if (typeof answer === "string") reply(ev.replyToken, [{ type: "text", text: answer.slice(0, 4900) }], owner);
    else if (!reply(ev.replyToken, answer.messages, true)) reply(ev.replyToken, [{ type: "text", text: answer.fallback.slice(0, 4900) }], true);  // LINE refused the cards
  }
  return ContentService.createTextOutput("ok");
}

function locked(work) {  // two quick changes must not overwrite each other's edit
  const lock = LockService.getScriptLock();
  lock.waitLock(20000);
  try { return work(); } finally { lock.releaseLock(); }
}

// The website's Shows tab: {site: 1, pass, action: "check", "add", "remove", "undo", "platform" or "time", id: AniList id, or several to
// remove, platform: one of PLATFORMS, or "" for none, and for "time" also day: "Mon", time: "22:30", early: days before Japan} -> {ok, name} or {ok: false, error}.
// After 10 wrong passcodes it takes none for an hour (LINE still works), so it can't be guessed.
function fromSite(body, props) {
  const pass = props.getProperty("SITE_PASSCODE") || "", cache = CacheService.getScriptCache();
  if (pass.length < 8) return { ok: false, error: "The website can't change the list yet: SITE_PASSCODE isn't set (8 characters or more)." };
  try {
    return locked(() => {
      const wrong = Number(cache.get("wrong") || 0);
      if (wrong >= 10) return { ok: false, error: "Too many wrong passcodes. Try again in an hour, or use LINE." };
      if (String(body.pass) !== pass) {
        cache.put("wrong", String(wrong + 1), 3600);
        return { ok: false, wrong: true, error: "That's not the passcode." };
      }
      const id = String(body.id || "");
      if (body.action === "check") return { ok: true };
      if (body.action === "undo") return { ok: true, name: undo() };
      if (body.action === "remove" && /^\d{1,9}(,\d{1,9})+$/.test(id)) return { ok: true, name: removeLines(id.split(",")).length + " shows" };
      if (!/^\d{1,9}$/.test(id)) throw new Error("no show given");
      if (body.action === "add") return { ok: true, name: addById(id).name };
      if (body.action === "platform") return { ok: true, name: setPlatform(id, String(body.platform || "")) };
      if (body.action === "time") return { ok: true, name: setTime(id, body) };
      if (body.action === "remove") return { ok: true, name: label(removeLine(id)) };
      throw new Error("unknown action");
    });
  } catch (err) {
    return { ok: false, error: "That didn't work: " + err.message };
  }
}

// Where a show comes out, in thai_times.txt. Another platform's day and time don't carry over ("- | -": the watcher uses
// Japanese TV's, or what it learns from Muse and Ani-One); "" takes the line out, so the watcher names it only if it can.
const PLATFORMS = ["Netflix", "Disney+", "Bilibili", "Muse Thailand", "Ani-One Thailand"];
function setPlatform(id, platform) {
  if (platform && PLATFORMS.indexOf(platform) < 0) throw new Error("unknown platform");
  const f = readFile("thai_times.txt"), lines = f.text.replace(/\n+$/, "").split("\n");
  const at = lines.findIndex(l => !l.startsWith("#") && l.split("|")[0].trim() === id);
  if (at >= 0 && lines[at].split("|")[1].trim() === platform) return platform;   // its day and time stay
  if (at < 0 && !platform) return platform;
  if (at >= 0) lines.splice(at, 1);
  if (platform) lines.push(`${id} | ${platform} | - | -`);
  writeFile("thai_times.txt", lines.join("\n") + "\n", f.sha, "Set platform from the website");
  return platform;
}

// The weekly day and Thai time a show comes out on its platform, in thai_times.txt
function setTime(id, b) {
  const early = Number(b.early || 0);
  if (PLATFORMS.indexOf(b.platform) < 0) throw new Error("choose the platform first");
  if (!/^(Mon|Tue|Wed|Thu|Fri|Sat|Sun)$/.test(b.day) || !/^([01]\d|2[0-3]):[0-5]\d$/.test(b.time) || !(early % 1 === 0 && early >= 0 && early <= 60)) throw new Error("not a day and time");
  const f = readFile("thai_times.txt"), line = `${id} | ${b.platform} | ${b.day} | ${b.time}${early ? " | " + early : ""}`;
  const lines = f.text.replace(/\n+$/, "").split("\n").filter(l => l.startsWith("#") || l.split("|")[0].trim() !== id);
  writeFile("thai_times.txt", lines.concat(line).join("\n") + "\n", f.sha, "Set release time from the website");
  return line;
}

function handle(text) {
  const words = text.split(/\s+/);
  const cmd = words[0].toLowerCase(), arg = words.slice(1).join(" ").trim();
  if (/^https?:\/\/\S+$/.test(text)) return addManga(text);
  if (cmd === "add" && (!arg || /^https?:/.test(arg))) return addManga(arg);
  if (cmd === "add") return search(arg);
  if (cmd === "anime" && arg) return search(arg);
  if (cmd === "thai") return addThai(arg);
  if (cmd === "remove") return remove(arg);
  if (cmd === "list" && !arg) return list();
  if (cmd === "undo" && !arg) return undone();
  if (["help", "hi", "hello", "menu", "?", "anime"].indexOf(text.toLowerCase()) >= 0) return HELP;
  return search(text);
}

// a tapped button: "add <AniList id>", "del <AniList id, or a manga link's hash>", "undo", or "ask" (+ Add anime)
function tap(data) {
  const [what, key] = data.split(" ");
  if (what === "add") return added(addById(key));
  if (what === "del") return removed(removeLine(key));
  if (what === "undo") return undone();
  return "Send the anime's title, for example:\nblue box";
}

// remembers one change, for Undo: `lines` ([{line, at}]) were put in or taken out of `path`, one after another, at line numbers `at`
function remember(path, lines, wasAdded) {
  PropertiesService.getScriptProperties().setProperty("LAST", JSON.stringify({ path: path, lines: lines, added: wasAdded }));
}
function undo() {  // -> the name of the series it put back or took out
  const props = PropertiesService.getScriptProperties(), last = JSON.parse(props.getProperty("LAST") || "null");
  if (!last) throw new Error("there's nothing to undo");
  const f = readFile(last.path), lines = f.text.replace(/\n+$/, "").split("\n"), changed = last.lines || [last];  // (one on its own: from before Dec 2026)
  changed.slice().reverse().forEach(c => {  // the last one first, so each goes back where it was
    const key = lineKey(c.line), at = lines.findIndex(l => l.trim() && !l.startsWith("#") && lineKey(l) === key);  // by its id: the watcher may have filled the line in since
    if (last.added) {
      if (at < 0) throw new Error("it's no longer on the list");
      lines.splice(at, 1);
    } else if (at < 0) lines.splice(Math.min(c.at, lines.length), 0, c.line);
  });
  writeFile(last.path, lines.join("\n") + "\n", f.sha, "Undo from LINE or the website");
  props.deleteProperty("LAST");
  return changed.length > 1 ? changed.length + " shows" : label(changed[0].line);
}
function undone() { const name = undo(); return "Undone: " + name; }

// what a button calls a line: an anime's AniList id, or a short hash of a series' link (LINE takes 300 characters at most)
function lineKey(line) {
  if (!/^\s*https?:/.test(line)) return (line.split("|")[1] || "").trim();
  return "h" + Utilities.computeDigest(Utilities.DigestAlgorithm.MD5, line.trim(), Utilities.Charset.UTF_8).slice(0, 8).map(b => ((b + 256) % 256).toString(16).padStart(2, "0")).join("");
}
function removeLines(keys) {  // all from one file, as one change (one Undo) -> [{line, at}], those taken out
  const path = /^h/.test(keys[0]) ? "urls.txt" : "anime.txt", f = readFile(path), lines = f.text.split("\n"), out = [];
  keys.forEach(key => {
    const at = lines.findIndex(l => l.trim() && !l.startsWith("#") && lineKey(l) === key);
    if (at >= 0) out.push({ line: lines.splice(at, 1)[0], at: at });
  });
  if (!out.length) throw new Error("it's no longer on the list");
  writeFile(path, lines.join("\n"), f.sha, "Remove series from LINE or the website");
  remember(path, out, false);
  return out;
}
const removeLine = key => removeLines([key])[0].line;
function removed(line) {
  const name = label(line);
  return {
    messages: [{ type: "flex", altText: "Removed " + name, contents: bubble(name, "Removed", knownCover(line), "kilo", button("Undo", "undo")) }],
    fallback: `Removed: ${name}\nWrong one? Send: undo`,
  };
}

function addManga(url) {
  if (!/^https?:\/\/\S+$/.test(url)) return "Send it like this:\nadd https://manga-lc.net/manga/reborn-rich/";
  // a site's home page (nothing after its name) is no series: the watcher skips such a line
  if (!url.split(/[?#]/)[0].split("/").slice(3).some(p => p && p !== "list")) return "That's a site's front page, not a series. Send the series' own page:\nadd https://manga-lc.net/manga/reborn-rich/";
  const f = readFile("urls.txt");
  const lines = f.text.split("\n").filter(l => l.trim());
  if (lines.some(l => l.trim() === url)) return "Already tracked:\n" + seriesName(url);
  writeFile("urls.txt", lines.concat(url).join("\n") + "\n", f.sha, "Add series from LINE");
  remember("urls.txt", [{ line: url, at: lines.length }], true);
  const host = url.split("/")[2].replace(/^(www|m)\./, "");
  const untested = KNOWN_SITES.indexOf(host) < 0 ? "\n\nThis site hasn't been tested. If the watcher can't read it, it's skipped." : "";
  const note = `Within 10 minutes it records what's out now; alerts start from the next new chapter.${untested}`;
  return {
    messages: [{ type: "flex", altText: "Added " + seriesName(url), contents: bubble(seriesName(url), "Added", pageCover(url), "kilo") },
               { type: "text", text: note }],
    fallback: `Added: ${seriesName(url)}\n\n${note}`,
  };
}

function anilist(query, variables) {  // -> [AniList's answer, anime.txt], asked for together
  const [res, list] = UrlFetchApp.fetchAll([{
    url: "https://graphql.anilist.co", method: "post", contentType: "application/json", muteHttpExceptions: true, payload: JSON.stringify({ query: query, variables: variables }),
  }, github("get", "anime.txt")]);
  if (res.getResponseCode() !== 200) throw new Error("AniList isn't answering right now, try again in a minute");
  return [JSON.parse(res.getContentText()).data, fileIn(list)];
}
const FIELDS = "id status season seasonYear format coverImage{large} title{romaji english}";
const over = m => m.status === "FINISHED" || m.status === "CANCELLED";
// without a leading "#" (#COMPASS 2.0): a line starting with one is a comment in anime.txt, which the watcher skips
const animeName = m => (m.title.english || m.title.romaji).replace(/\|/g, "/").replace(/^[#\s]+/, "") || "AniList " + m.id;
const about = m => [m.season && m.seasonYear ? m.season[0] + m.season.slice(1).toLowerCase() + " " + m.seasonYear : "", m.format].filter(Boolean).join(", ");

// a title -> cards of the anime it may mean, each with an Add button; airing and upcoming ones first
function search(title) {
  const [data, file] = anilist(`query($s:String){Page(perPage:10){media(search:$s,type:ANIME,format_not:MUSIC,sort:[SEARCH_MATCH]){${FIELDS}}}}`, { s: title }), found = data.Page.media;
  if (!found.length) return `Couldn't find "${title}" on AniList. Try the English or Japanese title.\n\n${HELP}`;
  const mine = file.text.split("\n").filter(l => !l.startsWith("#")).map(lineKey);
  const media = found.filter(m => !over(m)).concat(found.filter(over));
  const cards = media.map(m => {
    const have = mine.indexOf(String(m.id)) >= 0;
    return bubble(animeName(m), about(m) + (have ? " · on your list" : over(m) ? " · finished" : ""), m.coverImage && m.coverImage.large, null,
                  have ? button("Remove", "del " + m.id) : over(m) ? null : button("Add", "add " + m.id, true));
  });
  return { messages: [carousel(`Anime matching "${title}"`.slice(0, 300), cards)],
           fallback: "LINE couldn't show the cards. Found:\n" + media.map(m => `- ${animeName(m)} (${about(m)})`).join("\n") };
}

function addById(id) {  // -> {name, about, cover}
  const [data, f] = anilist(`query($i:Int){Media(id:$i,type:ANIME){${FIELDS}}}`, { i: Number(id) }), m = data.Media;
  if (!m) throw new Error("AniList has no such anime");
  const name = animeName(m);
  if (f.text.split("\n").some(l => !l.startsWith("#") && lineKey(l) === String(m.id))) throw new Error(name + " is already on your list");
  const line = `${name} | ${m.id}`, text = f.text.replace(/\n*$/, "\n");
  writeFile("anime.txt", text + line + "\n", f.sha, "Add anime from LINE or the website");
  remember("anime.txt", [{ line: line, at: text.split("\n").length - 1 }], true);
  return { name: name, about: about(m), cover: m.coverImage && m.coverImage.large };
}
function added(a) {
  const note = `If it's on YouTube with Thai subs, send its Thai name so the card can open the episode:\nthai ชื่อไทย\n\n` +
               `If an episode aired in the past week, you'll get an alert for it at the next check.`;
  return {
    messages: [{ type: "flex", altText: "Added " + a.name, contents: bubble(a.name, "Added · " + a.about, a.cover, "kilo", button("Undo", "undo")) },
               { type: "text", text: note }],
    fallback: `Added: ${a.name}\n(${a.about})\n\n${note}\n\nWrong show? Send: undo`,
  };
}

// adds a Thai name to the YouTube keywords of the anime added last (the bottom line of anime.txt)
function addThai(thai) {
  thai = thai.replace(/\|/g, " ").trim();
  if (!thai) return "Send it like this:\nthai ปฏิบัติการลับ บ้านโยซากุระ";
  const f = readFile("anime.txt"), lines = f.text.replace(/\n+$/, "").split("\n");
  const i = lines.map(l => l.trim() && !l.startsWith("#")).lastIndexOf(true);
  if (i < 0) return "There's no anime to add it to yet.";
  const r = lines[i].split("|").map(x => x.trim());
  const fields = r.slice(0, 5).concat([r.slice(5).join("|")]);  // the keywords field can itself contain |
  while (fields.length < 6) fields.push("");
  const words = fields[5] ? fields[5].split("|") : [];
  const key = thai.toLowerCase().replace(/[.*+?^${}()[\]\\]/g, "\\$&");
  if (words.indexOf(key) >= 0) return `${fields[0]} already has that Thai name.`;
  fields[5] = words.concat([key]).join("|");
  lines[i] = fields.join(" | ");
  writeFile("anime.txt", lines.join("\n") + "\n", f.sha, "Add Thai name from LINE");
  return `Added the Thai name to ${fields[0]}:\n${thai}`;
}

function remove(word) {
  if (!word) return "Send it like this:\nremove reborn-rich";
  const plain = t => t.toLowerCase().replace(/[-\s]+/g, " "), w = plain(word);  // as the list shows it, or as in its link
  const hits = [].concat.apply([], readFiles(["urls.txt", "anime.txt"]).map(tracked)).filter(l => plain(label(l)).includes(w));
  if (!hits.length) return `Nothing matches "${word}". Send "list" to see the names.`;
  if (hits.length > 1) return `More than one matches "${word}":\n` + hits.map(l => "- " + label(l)).join("\n") + "\nSend a longer part of the name.";
  return removed(removeLine(lineKey(hits[0])));
}

const tracked = f => f.text.split("\n").filter(l => l.trim() && !l.startsWith("#"));  // the lists as they are now; the watcher's files can be minutes behind
function list() {
  const got = UrlFetchApp.fetchAll([github("get", "urls.txt"), github("get", "anime.txt"), published("library.json"), published("schedule.json")]);
  const [urls, all] = got.slice(0, 2).map(fileIn).map(tracked), [lib, sched] = got.slice(2).map(r => JSON.parse(r.getContentText())), now = Date.now();
  const newest = s => Math.max.apply(null, Object.keys(s.old || {}).map(Number).concat(0));
  const over = s => s.total && newest(s) >= s.total && !s.episodes.some(e => e.at * 1000 > now);  // as the website's Finished group, once the last episode's link is in
  const done = sched.shows.filter(over).concat(sched.ended || []).map(s => String(s.id)), titles = all.filter(l => !done.includes(lineKey(l)));
  const anime = titles.map(l => {
    const s = sched.shows.find(x => String(x.id) === lineKey(l));
    if (!s) return { name: label(l), sub: "Waiting for first check", key: lineKey(l) };
    const next = s.episodes.find(e => e.at * 1000 > now), last = newest(s);
    const sub = next ? `EP ${pad(next.ep)} · ${Utilities.formatDate(new Date(next.at * 1000), "Asia/Bangkok", "d MMM HH:mm")}`
                     : last ? `Latest · EP ${pad(last)}` : "No date yet";
    return { name: s.name, sub: sub, cover: s.cover, key: lineKey(l), at: next ? next.at : 1e12 };
  }).sort((a, b) => (a.at || 1e12) - (b.at || 1e12));  // the next to air first
  const manga = urls.map(l => {
    const m = lib.manga.find(x => x.url === l.trim());
    return { name: readable(m ? m.name : label(l)), sub: m && m.latest ? "Latest · " + m.latest : "Waiting for first check", cover: m && m.cover, uri: m && m.open, key: lineKey(l) };
  });
  const rows = pages("Anime", anime).concat(pages("Manga", manga));
  const names = (what, a) => `${what} (${a.length})\n${a.map(l => "- " + label(l)).join("\n")}`, text = names("Manga", urls) + "\n\n" + names("Anime", titles);
  return { messages: rows.length <= 5 ? rows : rows.slice(0, 4).concat([{ type: "text", text: text.slice(0, 4900) }]), fallback: text };
}

// a name that's only a link's words: from-the-grave-and-back -> From The Grave And Back
const readable = name => /^[a-z0-9]+(-[^\s-]+){2,}$/.test(name) ? name.replace(/-/g, " ").replace(/\b[a-z]/g, c => c.toUpperCase()) : name;
const isPicture = url => /^https:\/\/\S+\.(jpe?g|png)(\?\S*)?$/i.test(url || "");  // LINE cards show JPEG/PNG over https only

// a list as swipeable pages in the anime website's style and light colours (SITE in watch.py): on its grey, a white card of 5
// rows, each its cover, name, detail and a Remove pill. LINE takes 12 pages and 50 KB a message, so 6 pages at most in one.
function pages(what, items) {
  const text = (t, size, color, more) => ({ type: "text", text: t, size: size, color: color, wrap: true, ...more });
  const row = i => ({ type: "box", layout: "horizontal", alignItems: "center", spacing: "md", paddingTop: "9px", paddingBottom: "9px",
    ...(i.uri ? { action: { type: "uri", label: "open", uri: i.uri } } : {}), contents: [
      { type: "box", layout: "vertical", flex: 0, width: "40px", height: "54px", cornerRadius: "9px", backgroundColor: "#F1F1F2",
        contents: isPicture(i.cover) ? [{ type: "image", url: i.cover, size: "full", aspectMode: "cover", aspectRatio: "20:27" }] : [] },
      { type: "box", layout: "vertical", flex: 1, contents: [text(i.name, "sm", "#17171A", { weight: "bold", maxLines: 2 }), text(i.sub, "xs", "#6B6B73", { margin: "xs" })] },
      { type: "box", layout: "vertical", flex: 0, cornerRadius: "99px", backgroundColor: "#FFE9E7", paddingTop: "7px", paddingBottom: "7px", paddingStart: "10px", paddingEnd: "10px",
        action: { type: "postback", label: "Remove", data: "del " + i.key }, contents: [text("Remove", "xs", "#B8443E", { weight: "bold", wrap: false })] },
    ] });
  const bubbles = chunks(items, 5).map((five, n, all) => ({ type: "bubble", size: "mega", body: { type: "box", layout: "vertical", backgroundColor: "#F5F5F7", paddingAll: "11px", paddingTop: "14px", spacing: "md", contents: [
    { type: "box", layout: "horizontal", paddingStart: "6px", paddingEnd: "6px", alignItems: "center", contents: [
      text(what, "md", "#17171A", { weight: "bold" }), text(`${items.length} · page ${n + 1} of ${all.length}`, "xs", "#6B6B73", { align: "end" })] },
    { type: "box", layout: "vertical", backgroundColor: "#FFFFFF", cornerRadius: "20px", paddingStart: "12px", paddingEnd: "12px", paddingTop: "3px", paddingBottom: "3px",
      contents: [].concat.apply([], five.map((i, k) => (k ? [{ type: "separator", color: "#E9E9EC" }] : []).concat(row(i)))) } ] } }));
  return chunks(bubbles, 6).map(b => carousel(`Your ${what.toLowerCase()} (${items.length})`, b));
}

function bubble(name, sub, image, size, foot) {
  const card = { type: "bubble", size: size || "micro",
    body: { type: "box", layout: "vertical", spacing: "xs", paddingAll: "10px", contents: [
      { type: "text", text: name, size: "xs", weight: "bold", wrap: true, maxLines: 2 },
      { type: "text", text: sub, size: "xxs", color: "#8E8E93", wrap: true, maxLines: 2 } ] } };
  if (isPicture(image))
    card.hero = { type: "image", url: image, size: "full", aspectRatio: "3:4", aspectMode: "cover" };
  if (foot) card.footer = { type: "box", layout: "vertical", paddingAll: "8px", paddingTop: "0px", contents: [foot] };
  return card;
}
function button(text, data, main) {
  return { type: "button", height: "sm", style: main ? "primary" : "secondary", ...(main ? { color: "#C24A44" } : {}),
           action: { type: "postback", label: text, data: data } };
}
// cover of a series being added: the page's preview image, or the one in its layout (some sites)
function pageCover(url) {
  try {
    const page = UrlFetchApp.fetch(url, { muteHttpExceptions: true, headers: { "User-Agent": "Mozilla/5.0" } }).getContentText();
    const m = page.match(/<meta property="og:image" content="([^"]+)"/) || page.match(/<div class="(?:summary_image|thumb)"[^>]*>[\s\S]*?<img[^>]+?(?:data-src|src)="([^"]+)"/);
    return m ? encodeURI(decodeURI(m[1])) : null;
  } catch (e) { return null; }
}
// cover of a tracked series, from what the watcher publishes (library.json for manga, schedule.json for anime)
function knownCover(line) {
  try {
    const link = /^\s*https?:/.test(line), d = JSON.parse(UrlFetchApp.fetchAll([published(link ? "library.json" : "schedule.json")])[0].getContentText());
    return (link ? d.manga : d.shows.concat(d.ended || [])).find(x => link ? x.url === line.trim() : x.name === label(line)).cover;
  } catch (e) { return null; }
}
function carousel(alt, bubbles) { return { type: "flex", altText: alt, contents: { type: "carousel", contents: bubbles } }; }
function chunks(a, n) { const out = []; for (let i = 0; i < a.length; i += n) out.push(a.slice(i, i + n)); return out; }
function pad(n) { return String(n).padStart(2, "0"); }
const published = path => ({ url: `https://raw.githubusercontent.com/${REPO}/${BRANCH}/${path}?t=${Date.now()}` });  // files the watcher publishes in the repository (public, so no token needed)

// a line's display name: the series slug for a link, the name before "|" for an anime
function label(line) {
  return /^\s*https?:/.test(line) ? seriesName(line.trim()) : line.split("|")[0].trim();
}
function seriesName(url) {
  let path = url.split("?")[0];
  try { path = decodeURIComponent(path); } catch (e) {}
  const parts = path.split("/").filter(p => p && p !== "list");
  return parts[parts.length - 1];
}

// requests as UrlFetchApp.fetchAll takes them: the ones that don't need each other's answers go out together
function github(method, path, payload) {
  const request = {
    url: `https://api.github.com/repos/${REPO}/contents/${path}` + (payload ? "" : `?ref=${BRANCH}`), method: method, muteHttpExceptions: true,
    headers: { Authorization: "Bearer " + PropertiesService.getScriptProperties().getProperty("GITHUB_TOKEN"), Accept: "application/vnd.github+json" },
  };
  if (payload) { request.contentType = "application/json"; request.payload = JSON.stringify(payload); }
  return request;
}
function fromGithub(res) {
  if (res.getResponseCode() >= 300) throw new Error(`GitHub answered ${res.getResponseCode()} (check GITHUB_TOKEN)`);
  return JSON.parse(res.getContentText());
}
function fileIn(res) {  // -> {sha, text}
  const f = fromGithub(res);
  return { sha: f.sha, text: Utilities.newBlob(Utilities.base64Decode(f.content.replace(/\n/g, ""))).getDataAsString("UTF-8") };
}
const readFiles = paths => UrlFetchApp.fetchAll(paths.map(p => github("get", p))).map(fileIn);
const readFile = path => readFiles([path])[0];
function writeFile(path, text, sha, message) {
  fromGithub(UrlFetchApp.fetchAll([github("put", path, { message: message, branch: BRANCH, sha: sha, content: Utilities.base64Encode(text, Utilities.Charset.UTF_8) })])[0]);
}

const QUICK = { items: [
  { type: "action", action: { type: "postback", label: "✕ Close", data: "close" } },
  { type: "action", action: { type: "postback", label: "＋ Add anime", data: "ask", inputOption: "openKeyboard" } },
  { type: "action", action: { type: "message", label: "My list", text: "list" } },
  { type: "action", action: { type: "message", label: "Undo", text: "undo" } },
] };

function reply(token, messages, quick) {
  if (quick) messages[messages.length - 1].quickReply = QUICK;
  const res = UrlFetchApp.fetch("https://api.line.me/v2/bot/message/reply", {
    method: "post", contentType: "application/json", muteHttpExceptions: true,
    headers: { Authorization: "Bearer " + PropertiesService.getScriptProperties().getProperty("LINE_TOKEN") },
    payload: JSON.stringify({ replyToken: token, messages: messages }),
  });
  return res.getResponseCode() === 200;
}
