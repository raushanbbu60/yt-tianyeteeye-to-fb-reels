function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function fetchLatestRssVideoId(channelId) {
  const url = `https://www.youtube.com/feeds/videos.xml?channel_id=${encodeURIComponent(channelId)}`;
  let lastErr;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const resp = await fetch(url, {
        method: "GET",
        headers: { "User-Agent": "Mozilla/5.0 (compatible; RSSWatcher/1.0)" },
      });
      if (resp.status >= 500) {
        console.log(`YouTube RSS transient HTTP ${resp.status}; will retry next minute.`);
        return null;
      }
      if (!resp.ok) throw new Error(`YouTube RSS HTTP ${resp.status}`);
      const xml = await resp.text();
      const entries = [...xml.matchAll(/<entry>([\s\S]*?)<\/entry>/g)].map((m) => {
        const block = m[1];
        const vidMatch = block.match(/<yt:videoId>([^<]+)<\/yt:videoId>/);
        const pubMatch = block.match(/<published>([^<]+)<\/published>/);
        return {
          id: vidMatch ? vidMatch[1].trim() : "",
          published: pubMatch ? Date.parse(pubMatch[1].trim()) || 0 : 0,
        };
      }).filter((e) => e.id);

      if (entries.length === 0) return null;
      entries.sort((a, b) => a.published - b.published);
      return entries[entries.length - 1].id;
    } catch (err) {
      lastErr = err;
      if (attempt < 2) await sleep(800 * (attempt + 1));
    }
  }
  throw lastErr;
}

async function triggerGithubWorkflow(env) {
  const url = `https://api.github.com/repos/${env.GITHUB_OWNER}/${env.GITHUB_REPO}/actions/workflows/${env.GITHUB_WORKFLOW}/dispatches`;
  let lastErr;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const resp = await fetch(url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${env.GITHUB_PAT}`,
          Accept: "application/vnd.github+json",
          "User-Agent": "yt-tianyeteeye-watcher",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref: env.GITHUB_REF || "main" }),
      });
      if (resp.ok) return;
      throw new Error(`GitHub dispatch failed (${resp.status}): ${(await resp.text()).slice(0, 200)}`);
    } catch (err) {
      lastErr = err;
      if (attempt < 2) await sleep(1000 * (attempt + 1));
    }
  }
  throw lastErr;
}

export default {
  async fetch() {
    return new Response("YouTube @tianyeteeye 1-minute watcher is active.\n", {
      status: 200,
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  },

  async scheduled(event, env, ctx) {
    const latestId = await fetchLatestRssVideoId(env.YT_CHANNEL_ID);
    if (!latestId) {
      return;
    }
    const kvKey = "latest:tianyeteeye";
    const seenKey = "seen:tianyeteeye";
    const prevId = await env.YT_TIANYETEEYE_STATE.get(kvKey);
    let seen = [];
    try {
      const rawSeen = await env.YT_TIANYETEEYE_STATE.get(seenKey);
      if (rawSeen) seen = JSON.parse(rawSeen);
    } catch (_) {}
    if (!Array.isArray(seen)) seen = [];
    if (prevId && !seen.includes(prevId)) seen.push(prevId);

    if (!seen.includes(latestId)) {
      await triggerGithubWorkflow(env);
      seen.push(latestId);
      await env.YT_TIANYETEEYE_STATE.put(kvKey, latestId);
      await env.YT_TIANYETEEYE_STATE.put(seenKey, JSON.stringify(seen.slice(-30)));
      console.log(`New YouTube video detected: ${latestId} (was: ${prevId || "none"}). Triggered GitHub Actions.`);
    } else {
      console.log(`Checked @tianyeteeye RSS; no new videos (${latestId}).`);
    }
  },
};
