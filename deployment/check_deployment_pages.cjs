// Browser check for /updated and /stra999egy against deployment/preview_deployment_pages.py.
//   python deployment/preview_deployment_pages.py 8791      (leave running), then:
//   PLAYWRIGHT_MODULE=<path> PORT=8791 OUT=<screenshot dir> node deployment/check_deployment_pages.cjs
// Run it against a FRESH preview server: the Strategy part creates and retires a deployment.
// The dashboard's strict CSP stays on (no eval), so this also proves the vendored chart library loads.
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");
const PORT = process.env.PORT || 8791,
  BASE = `http://127.0.0.1:${PORT}`;
const OUT = process.env.OUT || require("node:os").tmpdir();
const until = async (page, fn, arg, timeout = 10000) => {
  const end = Date.now() + timeout;
  for (;;) {
    if (await page.evaluate(fn, arg)) return;
    if (Date.now() > end)
      throw new Error("timeout waiting for: " + fn.toString().slice(0, 140));
    await new Promise((r) => setTimeout(r, 100));
  }
};

(async () => {
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const problems = [];
  try {
    for (const [label, viewport, scheme] of [
      ["desktop-dark", { width: 1440, height: 1000 }, "dark"],
      ["desktop-light", { width: 1440, height: 1000 }, "light"],
      ["mobile-dark", { width: 390, height: 844 }, "dark"],
    ]) {
      const ctx = await browser.newContext({
        viewport,
        colorScheme: scheme,
        httpCredentials: { username: "op", password: "pw" },
      });
      const page = await ctx.newPage(),
        requests = [];
      page.on("pageerror", (e) =>
        problems.push(`${label} pageerror: ${e.message}`),
      );
      page.on("console", (m) => {
        if (m.type() === "error" && !/status of 404/.test(m.text()))
          problems.push(`${label} console: ${m.text()}`);
      });
      page.on("response", (r) => {
        if (r.status() >= 400 && !r.url().endsWith("/favicon.ico"))
          problems.push(`${label} HTTP ${r.status()} ${r.url()}`);
      });
      page.on("request", (r) => {
        if (r.url().includes("/api/candles")) requests.push(r.url());
      });

      // ---------------- Updated Dashboard ----------------
      await page.goto(`${BASE}/updated`);
      await page.evaluate(() => localStorage.removeItem("dash-view"));
      await page.reload();
      await page.waitForSelector(".card .pnl .main");
      assert(
        await page.evaluate(() => !!document.getElementById("app-nav")),
        "left navigation is mounted",
      );
      // page finder: Ctrl+K opens it, search filters by name and description, a star pins to the rail
      await page.evaluate(() => localStorage.removeItem("qs-nav-pins"));
      await page.keyboard.press("Control+k");
      await page.waitForSelector("#app-atlas:not([hidden]) .at-row");
      assert.equal(
        await page.locator("#app-atlas .at-row").count(),
        13,
        "every page listed",
      );
      await page.fill("#app-atlas-q", "drawdown");
      assert.deepEqual(
        await page.$$eval("#app-atlas .at-row .tx b", (els) =>
          els.map((e) => e.childNodes[0].textContent),
        ),
        ["Record"],
        "searches descriptions",
      );
      await page.click('#app-atlas .star[data-pin="/record"]');
      assert(
        (await page
          .locator('#app-nav .nav-sec.pinned a[href="/record"]')
          .count()) === 1,
        "pinned to the rail",
      );
      await page.keyboard.press("Escape");
      assert(
        await page.evaluate(() => document.getElementById("app-atlas").hidden),
        "Escape closes the finder",
      );
      await page.evaluate(() => localStorage.removeItem("qs-nav-pins"));
      // Live is the default view: only live strategies and live deployments.
      // Open positions come first, then strategies awaiting a signal; paused ones get no card.
      assert.equal(await page.textContent("#viewSwitch .on"), "Live");
      await until(
        page,
        () =>
          document.querySelectorAll("#positions .card, #waiting .card")
            .length === 3,
      );
      // three card-sized charts: index, CE and PE of the selected strategy
      await until(
        page,
        () =>
          ["INDEX", "CALL", "PUT"].every((side) =>
            document.querySelector(`.chartcard[data-pane="${side}"] canvas`),
          ),
        null,
        15000,
      );
      // desk layout: every open position on one row; awaiting / paused sit to the right
      // when there is room and wrap under the positions when there is not; charts below
      const box = (id) =>
        page.evaluate((i) => {
          const r = document.getElementById(i).getBoundingClientRect();
          return {
            x: Math.round(r.left),
            y: Math.round(r.top),
            b: Math.round(r.bottom),
          };
        }, id);
      const [posB, waitB, chartB] = [
        await box("posSec"),
        await box("waitSec"),
        await box("chartPane"),
      ];
      const tops = await page.$$eval("#positions .card", (els) =>
        els.map((e) => Math.round(e.getBoundingClientRect().top)),
      );
      if (viewport.width >= 1200)
        assert(
          new Set(tops).size === 1,
          `${label}: open positions share one row ${tops}`,
        );
      assert(
        (waitB.x > posB.x && Math.abs(waitB.y - posB.y) <= 2) ||
          waitB.y >= posB.b,
        `${label}: awaiting right of or under positions ${JSON.stringify([posB, waitB])}`,
      );
      assert(
        (chartB.y >= posB.b && chartB.y >= waitB.b - 1) || chartB.y >= posB.b,
        `${label}: charts below the positions`,
      );
      // clicking the held contract opens its own chart with entry / SL / target lines
      await page.click("#positions .card .symbtn");
      await page.waitForSelector("#sm:not([hidden])");
      await until(
        page,
        () =>
          document.querySelector('#sm [data-sm="OPT"] canvas') &&
          document.querySelector('#sm [data-sm="IDX"] canvas'),
        null,
        15000,
      );
      await until(
        page,
        () => {
          const p = window.__updated.strike.panes.OPT;
          return p && p.plines && p.plines.Entry && p.plines.Stop;
        },
        null,
        10000,
      );
      assert(
        /Open position/.test(await page.textContent("#smTitle")),
        "popup marks the held contract",
      );
      await until(
        page,
        () => /3m[\s\S]*5m/.test(document.getElementById("smSt").textContent),
        null,
        10000,
      );
      await page.keyboard.press("Escape");
      assert(
        await page.evaluate(() => document.getElementById("sm").hidden),
        "Escape closes the strike popup",
      );
      // N2 is charted with its own Supertrend (21,1), shown as a line plus a value badge
      await until(
        page,
        () =>
          /ST\(21,1\) [\d.]+ [▲▼]/.test(
            document.querySelector('.chartcard[data-pane="INDEX"] [data-f=st]')
              ?.textContent || "",
          ),
        null,
        10000,
      );
      assert(
        requests.some(
          (u) => u.includes("st_period=21") && u.includes("st_mult=1"),
        ),
        "Supertrend requested with the candles",
      );
      assert(
        /PE · 22500 PE · held/.test(
          await page.textContent('.chartcard[data-pane="PUT"] h3'),
        ),
        "PE chart shows the held strike",
      );
      // no flicker: the open-position box is built once and updated in place across refreshes
      await page.evaluate(() => {
        document.querySelector(
          "#positions .card .posbox [data-x=float]",
        ).__probe = 1;
      });
      // the chart keeps the user's zoom through its own 5 s refresh
      await page.evaluate(() =>
        window.__updated.panes.INDEX.chart
          .timeScale()
          .setVisibleLogicalRange({ from: 10, to: 30 }),
      );
      await page.waitForTimeout(6000);
      assert(
        await page.evaluate(
          () =>
            document.querySelector("#positions .card .posbox [data-x=float]")
              .__probe === 1,
        ),
        "position box is not rebuilt",
      );
      const range = await page.evaluate(() =>
        window.__updated.panes.INDEX.chart.timeScale().getVisibleLogicalRange(),
      );
      assert(
        range && Math.round(range.from) === 10 && Math.round(range.to) === 30,
        `chart zoom kept: ${JSON.stringify(range)}`,
      );
      assert.equal(
        await page.evaluate(() => typeof window.LightweightCharts),
        "object",
        "vendored chart library loaded",
      );
      assert.deepEqual(
        await page.$$eval("#positions .card h3", (els) =>
          els.map((e) => e.textContent),
        ),
        ["N2 live · ladder T1/T2", "N2 live · fixed 10 pts"],
      );
      assert.deepEqual(
        await page.$$eval("#waiting .card h3", (els) =>
          els.map((e) => e.textContent),
        ),
        ["Nifty Quick Scalp"],
      );
      assert.equal(
        await page.locator(".empty, #empty").count(),
        0,
        "no placeholder card",
      );
      // the day tiles repeated the hero: only the counts remain, in the hero line
      assert(/of \d+ running · LIVE/.test(await page.textContent("#hero")), "running count in the hero");
      assert.equal(await page.locator("#summary .stat").count(), 0, "no repeated day tiles");
      // global controls: summary shows the profit halt and policy; no halt banner while running
      assert(
        /profit halt ₹20,000/.test(await page.textContent("#gsum")),
        "profit halt in the controls summary",
      );
      assert.equal(
        await page.locator(".alert.halt").count(),
        0,
        "no halt banner while running",
      );
      await page.click("#gctl > summary");
      assert.equal(
        await page.evaluate(
          () => getComputedStyle(document.getElementById("gResume")).display,
        ),
        "none",
        "Resume hidden while running",
      );
      assert.equal(
        await page.inputValue("#gctl [data-k=closed_profit_halt_rupees]"),
        "20000",
      );
      await page.fill("#gctl [data-k=closed_profit_halt_rupees]", "30000");
      const savedHalt = page.waitForRequest(
        (r) => r.url().endsWith("/risk/entry-policy") && r.method() === "PUT",
      );
      await page.click("#gctl form[data-gf=profit] button[type=submit]");
      assert.deepEqual(JSON.parse((await savedHalt).postData()), {
        closed_profit_halt_rupees: 30000,
      });
      // a halted bot gets a red banner with the reason and a Resume action
      // render and read in one step: the 2 s poll redraws the real (running) state right after
      const halted = await page.evaluate(async () => {
        const s = await (await fetch("/api/status")).json();
        Object.assign(s.global_risk, {
          operational_halted: true,
          halted_at: new Date().toISOString(),
          halt_reason: "Profit halt: after-charges P&L Rs21,691 above Rs20,000",
        });
        window.__updated.render(s);
        const banner = document.querySelector(".alert.halt");
        return {
          text: banner ? banner.textContent : "",
          resume: !!(banner && banner.querySelector("[data-g=resume]")),
          haltHidden:
            getComputedStyle(document.getElementById("gHalt")).display ===
            "none",
        };
      });
      assert(
        /Bot halted since \d\d:\d\d/.test(halted.text) &&
          /Profit halt/.test(halted.text) &&
          /halts again/.test(halted.text),
        halted.text,
      );
      assert(
        halted.resume && halted.haltHidden,
        "resume action shown, Emergency Halt hidden while halted",
      );
      // the funds strip keeps funds and margin only; after-charges, charges and Dhan P&L are in the hero
      const funds = await page.textContent("#funds");
      assert(!/P&L after charges|Charges|Dhan P&L/.test(funds), funds);
      assert(/Funds available₹36,970/.test(funds), funds);
      assert(/P&L after charges\+₹2,005/.test(await page.textContent("#hero")), "after charges in the hero");
      assert(
        /used ₹12,878 of ₹49,848 · 26%/.test(funds) &&
          /Next entry marginCE/.test(funds),
        funds,
      );
      const live1 = page.locator("#positions .card").first();
      assert.equal(
        await page.locator(".lvl").count(),
        0,
        "T1 fired and T2 is the only level left, already in the Next ladder box",
      );
      assert(
        !/✓ T1/.test(await live1.locator(".posbox").textContent()),
        "a fired ladder level is not repeated",
      );
      assert(
        /Combined order/.test(await live1.locator(".posbox").textContent()),
      );
      // exit settings changed on the open position are shown (audit log)
      assert(
        !/Edited/.test(await live1.locator(".posbox").textContent()),
        "a past exit edit is not repeated on the card",
      );
      // in a trade the head tags are the exit setup, saying when there is no target or stop
      const exitTagText = await live1.locator(".tagrow").textContent();
      assert(/ladder \d left|T \d/.test(exitTagText) && /SL |no SL/.test(exitTagText), exitTagText);
      // no fixed target (target_enabled false): the box shows the next ladder level, never the entry price
      assert.equal(
        await live1.locator(".posbox [data-x=target]").textContent(),
        "T2 145.20",
        "next ladder level shown instead of a target",
      );
      // in a trade the strip shows only what can close it, with the nearest exit highlighted
      const watch = await live1.locator(".mon").textContent();
      assert(
        /Exit watch/.test(watch) &&
          /Nearest exit/.test(watch) &&
          /Next profit booking/.test(watch),
        watch,
      );
      assert(
        !/Monitoring/.test(watch),
        "no monitored-strike list on an open position",
      );
      assert.equal(
        await live1.locator("details.exitplan:not(.posedit)").count(),
        1,
        "open position has an exit-plan editor",
      );
      // a blank ladder row takes an absolute premium price (₹150 is T at 150, not entry + 150),
      // previews the level, and is saved as points above the entry (121.00)
      const plan = live1.locator("details.exitplan:not(.posedit)");
      await plan.locator("summary").click();
      const row2 = plan.locator("[data-row]").nth(1);
      assert.equal(await row2.locator("[data-k=trigger]").inputValue(), "price", "blank rows default to a ₹ price");
      await row2.locator("[data-k=value]").fill("150");
      await row2.locator("[data-k=amount]").fill("1");
      assert(/→ T2 at ₹150\.00 \(\+29\.00 pts from entry/.test(await row2.locator("[data-hint]").textContent()), "ladder price preview");
      const laddered = page.waitForRequest((r) => r.method() === "POST" && /exit_ladder/.test(r.postData() || ""));
      await plan.locator("button[type=submit]").click();
      const sent = JSON.parse((await laddered).postData()).exit_ladder;
      assert(sent.some((l) => l.trigger === "points" && l.value === 29 && l.amount === 1), `price sent as points: ${JSON.stringify(sent)}`);
      await plan.locator("summary").click();
      assert.equal(
        await live1.locator("details.posedit").count(),
        1,
        "open position has a target/stop editor",
      );
      assert.equal(
        await live1.locator("[data-a=clone]").textContent(),
        "Run copy in PAPER",
      );
      // Settings goes to this deployment's own form, not the new-deployment form
      assert.equal(
        await live1.locator("a", { hasText: "Settings" }).getAttribute("href"),
        "/strategy#edit=NIFTY_N25_INDEX_CONSENSUS",
      );
      // the open position's target is edited in place and only changed fields are sent
      await live1.locator("details.posedit > summary").click();
      assert(
        await live1.locator("details.posedit").evaluate((d) => d.open),
        "position editor opens",
      );
      // typing slowly across several 2 s refreshes keeps focus and every keystroke
      const target = live1.locator("details.posedit [data-k=target]");
      await target.click();
      await target.fill("");
      for (const digit of "222") {
        await page.keyboard.type(digit);
        await page.waitForTimeout(2300);
      }
      assert.equal(
        await target.inputValue(),
        "222",
        "slow typing survives the status refresh",
      );
      assert(
        await target.evaluate((e) => e === document.activeElement),
        "target field keeps focus across refreshes",
      );
      await live1.locator("details.posedit [data-k=target]").fill("140");
      assert(
        /\+19\.00 pts/.test(
          await live1.locator("[data-hint=target]").textContent(),
        ),
        "target hint shows points from entry",
      );
      const posted = page.waitForRequest((r) =>
        r.url().endsWith("/api/deployments/NIFTY_N25_INDEX_CONSENSUS/position"),
      );
      await live1.locator("form[data-form=tgt] button[type=submit]").click();
      assert.deepEqual(JSON.parse((await posted).postData()), {
        target_price: 140,
      });
      await until(page, () =>
        /saved|updated/i.test(
          document.querySelector(
            "#positions .card form[data-form=tgt] [data-msg]",
          )?.textContent || "",
        ),
      );
      // the other exit controls: N2 exit rule, retrace and partial exit
      assert.equal(
        await live1.locator("form[data-form=trail] [data-k=mode]").inputValue(),
        "INDEX_ST_3M",
      );
      await live1
        .locator("form[data-form=trail] [data-k=mode]")
        .selectOption("HELD_ST_3M");
      const trailed = page.waitForRequest((r) =>
        r.url().endsWith("/api/deployments/NIFTY_N25_INDEX_CONSENSUS/trail"),
      );
      await live1.locator("form[data-form=trail] button[type=submit]").click();
      assert.deepEqual(JSON.parse((await trailed).postData()), {
        mode: "HELD_ST_3M",
        lots: 3,
      });
      await live1.locator("form[data-form=retrace] [data-k=points]").fill("8");
      const retraced = page.waitForRequest((r) =>
        r.url().endsWith("/api/deployments/NIFTY_N25_INDEX_CONSENSUS/position"),
      );
      await live1
        .locator("form[data-form=retrace] button[type=submit]")
        .click();
      assert.deepEqual(JSON.parse((await retraced).postData()), {
        retrace_points: 8,
        retrace_percent: 0,
      });
      await live1.locator("form[data-form=partial] [data-k=lots]").fill("1");
      await live1.locator("form[data-form=partial] [data-k=price]").fill("138");
      await live1
        .locator("form[data-form=partial] [data-k=rule]")
        .selectOption("INDEX_ST_1M");
      const partial = page.waitForRequest((r) =>
        r.url().endsWith("/api/deployments/NIFTY_N25_INDEX_CONSENSUS/position"),
      );
      await live1
        .locator("form[data-form=partial] button[type=submit]")
        .click();
      assert.deepEqual(JSON.parse((await partial).postData()), {
        partial_exit_lots: 1,
        partial_exit_price: 138,
        partial_exit_rule: "INDEX_ST_1M",
      });
      // exit is two-step: the first click only arms it
      await live1.locator("[data-a=exit]").click();
      assert.equal(
        await live1.locator("[data-a=exit]").textContent(),
        "Confirm exit",
      );
      // the charts follow the first open position by default
      assert.equal(
        await page.inputValue("#chartPick"),
        "NIFTY_N25_INDEX_CONSENSUS",
      );

      // clicking a card charts it; the timeframe applies to all three charts
      const waiting = page.locator("#waiting .card").first();
      await waiting.locator(".pnl").click();
      assert.equal(await page.inputValue("#chartPick"), "EXISTING");
      const before = requests.length;
      await page.click('#chartTf [data-t="3"]');
      await page.waitForTimeout(800);
      for (const sid of ["13", "46001", "46002"])
        assert(
          requests
            .slice(before)
            .some(
              (u) =>
                u.includes("security_id=" + sid + "&") && u.includes("tf=3"),
            ),
          `3m candles requested for ${sid}`,
        );
      assert(
        requests
          .slice(before)
          .some((u) => u.includes("st_period=10") && u.includes("st_mult=1")),
        "Quick Scalp charts use its ST(10,1)",
      );
      await page.selectOption("#chartSt", "off");
      await until(
        page,
        () =>
          document.querySelector('.chartcard[data-pane="INDEX"] [data-f=st]')
            .hidden,
      );
      await page.selectOption("#chartSt", "auto");
      assert(
        (await page.locator('#chartTf [data-t="3"]').getAttribute("class")) ===
          "on",
      );
      await page.click('#chartTf [data-t="1"]');
      await waiting.locator("details.trades summary").click();
      assert(
        (await waiting.locator("tbody tr").count()) >= 2,
        "today trades listed",
      );
      // home extras: hero with day high / low and grade, register, medal shelf, banked today
      assert(
        /high \+₹18,450/.test(await page.textContent("#hero")) &&
          /kept \d+%/.test(await page.textContent("#hero")),
        "hero line",
      );
      assert((await page.locator("#hero .grade").count()) === 1, "day grade");
      assert(
        (await page.locator("#register .rg").count()) >= 2,
        "register rows",
      );
      assert(
        (await page.locator("#medals .md").count()) >= 2 &&
          (await page.locator("#banked .bkr").count()) >= 2,
        "medal shelf and banked today",
      );
      // a trade row opens its autopsy: option and index travel, tracking and a 1m chart
      await waiting.locator("tr[data-trade]").first().click();
      await page.waitForSelector("#apBody .aptile");
      assert(
        (await page.locator("#apBody .aptile").count()) >= 20,
        "autopsy tiles",
      );
      assert(
        /How far each one travelled/.test(await page.textContent("#apBody")),
        "travel section",
      );
      await page.waitForSelector("#apChart canvas");
      await page.keyboard.press("Escape");
      assert(
        await page.evaluate(() => document.getElementById("ap").hidden),
        "Escape closes the trade details",
      );

      // Paper view
      await page.click('#viewSwitch [data-view="paper"]');
      await until(
        page,
        () =>
          document.querySelectorAll("#positions .card, #waiting .card")
            .length === 3,
      );
      assert.deepEqual(
        await page.$$eval("#positions .card h3", (els) =>
          els.map((e) => e.textContent),
        ),
        ["Nifty Supertrend (N2)"],
      );
      assert.deepEqual(
        await page.$$eval("#waiting .card h3", (els) =>
          els.map((e) => e.textContent),
        ),
        ["Nifty scalp · 2 lots", "Sensex slow chart"],
      );
      assert.deepEqual(
        await page.$$eval("#idle .t", (els) => els.map((e) => e.textContent)),
        ["Sensex Quick Scalp", "N2 · 5m exit"],
        "paused strategies are listed, not carded",
      );
      assert(/running · PAPER/.test(await page.textContent("#hero")));
      // no restart-pause banner: the Paused list already has a Start button per strategy
      assert(
        !/paused since the last restart/.test(await page.textContent("#alerts")),
        "no restart-pause banner",
      );
      const paperPos = page.locator("#positions .card").first();
      assert(
        /NIFTY-22500-PE/.test(await paperPos.locator(".posbox").textContent()),
      );
      // In a trade the headline is this entry's P&L, floating (118-121)*130 = -390;
      // the day total (booked 715 + floating -390 = +325) is the small note.
      assert(
        /−₹390|-₹390/.test(await paperPos.locator(".pnl .main").textContent()),
        "headline = current entry P&L",
      );
      assert(
        /Day\s*\+₹325/.test(await paperPos.locator(".pnl .meta").textContent()),
        "day P&L = booked + floating in the day box",
      );
      // compact head: index chip, settings tags, win/loss bar and best / worst / per-trade footer
      assert.equal(
        await paperPos.locator("[data-f=idx]").textContent(),
        "NIFTY",
      );
      assert(
        (await paperPos.locator(".tagrow .chip").count()) >= 2,
        "settings tags",
      );
      assert(
        !/best|per trade|booked/.test(await paperPos.locator(".dayline").textContent()),
        "in a trade the day strip is just the day total",
      );
      const paperTags = await paperPos.locator(".tagrow").textContent();
      assert(!/09:15 high|lot/.test(paperTags), "no entry settings once in the trade: " + paperTags);
      assert.equal(
        await paperPos.locator(".pnl .boxes, .pnl .pkrow").count(),
        0,
        "no booked box or day peak / low in a trade",
      );
      // no entry-time comparisons or high / low text: the range bar carries H / L
      assert(
        !/in favour|\(entry -0\.48\)/.test(await paperPos.locator(".posbox").textContent()),
        "no entry-time comparison lines",
      );
      assert.equal(await paperPos.locator(".posbox .xrow").count(), 0, "no high / low text row");
      assert.equal(
        await paperPos.locator(".pbar .mk.hi").count(),
        1,
        "high marker on the range bar",
      );
      await paperPos.locator("details.trades summary").click();
      assert(
        /Opt pts/.test(
          await paperPos.locator("details.trades thead").textContent(),
        ),
        "trades table has option points",
      );
      assert(
        /\+11\.00/.test(
          await paperPos.locator("details.trades tbody").textContent(),
        ),
        "closed trade shows option points captured",
      );
      // the pending (202) chart explains itself instead of looking broken
      await page.locator("#waiting .card").nth(1).locator(".pnl").click();
      await until(page, () =>
        /Loading (candles|chart)/.test(
          document.querySelector('.chartcard[data-pane="CALL"]').textContent,
        ),
      );
      await until(page, () =>
        /No PE contract yet/.test(
          document.querySelector('.chartcard[data-pane="PUT"]').textContent,
        ),
      );
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        `${label}: horizontal scroll`,
      );
      // the Trade log lists exit edits per trade
      await page.goto(`${BASE}/trades`);
      await page.evaluate(() => localStorage.setItem("trade-log-mode", ""));
      await page.reload();
      await until(page, () =>
        /✎ 1/.test(document.getElementById("rows").textContent),
      );
      assert(
        /target 140 → 150/.test(
          await page.locator("#rows td[title]").first().getAttribute("title"),
        ),
        "edit details in the tooltip",
      );
      // the Dashboard's Settings link opens that deployment's parameter form
      await page.goto(`${BASE}/strategy#edit=NIFTY_N25_INDEX_CONSENSUS`);
      await until(
        page,
        () =>
          !!document.querySelector(
            '.dep[data-id="NIFTY_N25_INDEX_CONSENSUS"] .edit.on',
          ),
      );
      await page.goto(`${BASE}/updated`);
      // the view choice is remembered
      await page.reload();
      await until(
        page,
        () =>
          document.querySelector("#viewSwitch .on")?.textContent === "Paper",
      );
      await page.click('#viewSwitch [data-view="live"]');

      // theme toggle flips the palette without errors
      await page.click("#theme");
      await page.waitForTimeout(150);
      await page.screenshot({
        path: path.join(OUT, `updated-${label}.png`),
        fullPage: true,
      });
      await ctx.close();
    }

    // ---------------- Session strip, market clock and candle countdown ----------------
    {
      const ctx = await browser.newContext({
        viewport: { width: 1366, height: 900 },
        colorScheme: "dark",
        httpCredentials: { username: "op", password: "pw" },
      });
      // Wednesday 18 Nov 2026, 10:01:30 IST, ticking from there
      await ctx.addInitScript(() => {
        const fixed = Date.UTC(2026, 10, 18, 4, 31, 30),
          start = Date.now(),
          real = Date.now.bind(Date);
        Date.now = () => fixed + (real() - start);
      });
      const page = await ctx.newPage();
      page.on("pageerror", (e) =>
        problems.push(`session strip pageerror: ${e.message}`),
      );
      await page.goto(`${BASE}/updated`);
      await page.waitForSelector("#sessionHead .sbox");
      assert.equal(
        await page.locator("#sessionHead .sbox").count(),
        5,
        "open now, booked, day high, index, net today",
      );
      assert(
        /Net today/i.test(await page.textContent("#sessionHead")),
        "net today box",
      );
      await until(page, () =>
        /Market open · closes in 5h 2[78]m/.test(
          document.getElementById("sessClock").textContent,
        ),
      );
      const cds = await page.$$eval(".chartcard [data-f=cd]", (els) =>
        els.map((e) => e.textContent),
      );
      assert(
        cds.length === 3 && cds.every((t) => /^1m · 0:[0-3]\d$/.test(t)),
        "one-minute countdown on each chart: " + cds.join(" | "),
      );
      await page.click('#chartTf button[data-t="3"]');
      await until(page, () =>
        /^3m · 1:[0-3]\d$/.test(
          document.querySelector(".chartcard [data-f=cd]").textContent,
        ),
      );
      await page.screenshot({
        path: path.join(OUT, "session-strip.png"),
        clip: { x: 0, y: 0, width: 1366, height: 900 },
      });
      await ctx.close();
    }
    {
      const ctx = await browser.newContext({
        viewport: { width: 390, height: 844 },
        colorScheme: "dark",
        httpCredentials: { username: "op", password: "pw" },
      });
      // Saturday 21 Nov 2026, 12:00 IST: closed until Monday, no countdown
      await ctx.addInitScript(() => {
        const fixed = Date.UTC(2026, 10, 21, 6, 30, 0),
          start = Date.now(),
          real = Date.now.bind(Date);
        Date.now = () => fixed + (real() - start);
      });
      const page = await ctx.newPage();
      await page.goto(`${BASE}/updated`);
      await page.waitForSelector("#sessionHead .sbox");
      await until(page, () =>
        /Closed · opens Mon 09:15 \(in 1d 21h\)/.test(
          document.getElementById("sessClock").textContent,
        ),
      );
      assert.equal(
        await page.$$eval(
          ".chartcard [data-f=cd]",
          (els) => els.filter((e) => e.textContent).length,
        ),
        0,
        "no countdown when closed",
      );
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        "session strip: mobile horizontal scroll",
      );
      await ctx.close();
    }

    // ---------------- Career overview ----------------
    for (const [label, viewport] of [
      ["desktop", { width: 1366, height: 900 }],
      ["mobile", { width: 390, height: 844 }],
    ]) {
      const ctx = await browser.newContext({
        viewport,
        colorScheme: "dark",
        httpCredentials: { username: "op", password: "pw" },
      });
      const page = await ctx.newPage();
      page.on("pageerror", (e) =>
        problems.push(`overview ${label} pageerror: ${e.message}`),
      );
      await page.goto(`${BASE}/overview?mode=live`);
      await page.waitForSelector(".stat");
      assert.equal(
        await page.locator(".big").count(),
        4,
        "career, today, this week, this month",
      );
      assert.equal(await page.locator(".stat").count(), 14, "stat tiles");
      assert(
        /Net after costs/i.test(await page.textContent("#out")),
        "costs estimate tile",
      );
      assert(
        (await page.locator(".dbars > div").count()) >= 5,
        "the days chart",
      );
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        `overview ${label}: horizontal scroll`,
      );
      await page.screenshot({
        path: path.join(OUT, `overview-${label}.png`),
        fullPage: true,
      });
      await ctx.close();
    }

    // ---------------- Stock options screener ----------------
    for (const [label, viewport] of [
      ["desktop", { width: 1366, height: 900 }],
      ["mobile", { width: 390, height: 844 }],
    ]) {
      const ctx = await browser.newContext({
        viewport,
        colorScheme: "dark",
        httpCredentials: { username: "op", password: "pw" },
      });
      await ctx.addInitScript(() => {
        try {
          localStorage.removeItem("screener-ui");
        } catch (e) {}
      });
      const page = await ctx.newPage();
      page.on("pageerror", (e) =>
        problems.push(`screener ${label} pageerror: ${e.message}`),
      );
      await page.goto(`${BASE}/screener`);
      await page.waitForSelector("tbody tr.row");
      assert.equal(
        await page.locator("tbody tr.row").count(),
        8,
        "eight stocks in the mock scan",
      );
      assert(
        /PHASE 1 · DISPLAY ONLY/.test(await page.textContent("#status")) &&
          /Scanning/.test(await page.textContent("#status")),
        "status line",
      );
      assert(
        /TCS · Financial Results/.test(await page.textContent("#status")),
        "events listed",
      );
      assert((await page.locator("#picks .pk").count()) >= 1, "picks panel");
      assert(
        /✓ pick/.test(await page.textContent("#out")),
        "a pick in the table",
      );
      await page.click('#dir button[data-v="PE"]');
      assert(
        (await page.locator("tbody tr.row").count()) < 8,
        "direction filter",
      );
      await page.click('#dir button[data-v="all"]');
      await page.click('#min button[data-v="60"]');
      const strong = await page.locator("tbody tr.row").count();
      assert(strong >= 1 && strong < 8, "score filter " + strong);
      await page.click('#min button[data-v="0"]');
      await page.click('tbody tr.row[data-sym="RELIANCE"]');
      await page.waitForSelector("tr.detail svg.spark path.ln");
      assert.equal(
        await page.locator("tr.detail .comp .sbar").count(),
        6,
        "six component bars",
      );
      // Supertrend strategy panel and the replay player
      assert.equal(
        await page.locator("#stOut tr.strow").count(),
        3,
        "picked stocks only by default",
      );
      assert(/Picked: 3 of 8/.test(await page.textContent("#stSum")), "picked count");
      await page.click("#stPicked");
      assert.equal(
        await page.locator("#stOut tr.strow").count(),
        8,
        "all eight stocks when unticked",
      );
      await page.click("#stPicked");
      assert(
        /IN CE 1050/.test(await page.textContent("#stOut")),
        "the open paper trade in the Supertrend table",
      );
      assert.equal(
        await page.locator("#stTrades .tcard").count(),
        2,
        "one closed and one open paper trade",
      );
      assert(
        /below Supertrend/.test(await page.textContent("#stTrades")),
        "exit reason in the paper trades",
      );
      assert.equal(await page.locator("#stOpen .stpos").count(), 1, "open position card");
      assert(/high after entry/.test(await page.textContent("#stTrades")), "high after entry on the trade cards");
      assert(await page.isVisible("#tradesPanel") && await page.isVisible("#simPanel"), "side columns");
      assert(/Trade 1/.test(await page.textContent("#stTrades")) && /Trade 2/.test(await page.textContent("#stTrades")), "trades numbered");
      await page.waitForFunction(() => /Next paper entries use/.test(document.getElementById("nextCfg").textContent));
      assert(/≈₹21\.20 → no T · no SL/.test(await page.textContent("#stOut")), "next entry plan on a picked stock");
      // exit simulator: the form, and a run reaching the simulator process (no saved bars in the mock)
      assert.equal(await page.locator("#simForm select").count(), 8, "simulator settings");
      assert.equal(await page.locator("#critForm input").count(), 12, "pick criteria fields");
      assert(/the live screener's \(score ±60, 4 of 6/.test(await page.textContent("#critSum")), "criteria default to the screener's");
      await page.click("#simRun");
      await page.waitForFunction(() => /saved 1-minute bars|picked stock/.test(document.getElementById("simMsg").textContent), null, { timeout: 60000 });
      assert(
        (await page.locator("#days button").count()) >= 2,
        "today and the rebuilt previous day",
      );
      assert(/Live/.test(await page.textContent("#pNote")), "live by default");
      const liveTime = await page.textContent("#pTime");
      await page.click("#pPrev");
      await page.waitForFunction(
        (t) => document.getElementById("pTime").textContent !== t,
        liveTime,
      );
      assert(
        await page.evaluate(() => document.body.classList.contains("replaying")),
        "step back replays",
      );
      assert(/^Scan at/.test(await page.textContent("#scanTitle")), "scan title in replay");
      await page.click("#pPlay");
      assert(/Pause/.test(await page.textContent("#pPlay")), "playing");
      await page.click("#pPlay");
      assert(/Play/.test(await page.textContent("#pPlay")), "paused");
      await page.locator("#days button").nth(1).click();
      await page.waitForFunction(() =>
        /rebuilt from Dhan 1-minute history/.test(document.getElementById("pNote").textContent),
      );
      assert(
        /No paper trades by this minute/.test(await page.textContent("#stTrades")),
        "the 09:31 trade is not shown at 09:16",
      );
      assert(/cannot be rebuilt/.test(await page.textContent("#out")), "no scans that day");
      assert.equal(await page.textContent("#pTime"), "09:16", "a past day opens at the start");
      await page.keyboard.press("ArrowRight");
      await page.waitForFunction(() => document.getElementById("pTime").textContent === "09:17");
      await page.click("#pLive");
      await page.waitForSelector("tbody tr.row");
      assert(
        !(await page.evaluate(() => document.body.classList.contains("replaying"))),
        "back to live",
      );
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        `screener ${label}: horizontal scroll`,
      );
      await page.screenshot({
        path: path.join(OUT, `screener-${label}.png`),
        fullPage: true,
      });
      await ctx.close();
    }

    // ---------------- The setups ----------------
    for (const [label, viewport] of [
      ["desktop", { width: 1366, height: 900 }],
      ["mobile", { width: 390, height: 844 }],
    ]) {
      const ctx = await browser.newContext({
        viewport,
        colorScheme: "dark",
        httpCredentials: { username: "op", password: "pw" },
      });
      await ctx.addInitScript(() => {
        try {
          localStorage.removeItem("setups-ui");
        } catch (e) {}
      });
      const page = await ctx.newPage();
      page.on("pageerror", (e) =>
        problems.push(`setups ${label} pageerror: ${e.message}`),
      );
      await page.goto(`${BASE}/setups?view=cards&days=all&mode=all`);
      await page.waitForSelector(".card");
      const cards = await page.$$eval(".card .nm", (els) =>
        els.map((e) => e.childNodes[0].textContent),
      );
      assert(
        cards.length >= 2 && !cards.includes("NIFTY_VWMA"),
        "running setups only: " + cards.join(" | "),
      );
      assert.equal(
        await page.locator(".card").first().locator(".vchip.KEEP").count(),
        1,
        "a KEEP setup ranks first by verdict",
      );
      assert.equal(
        await page.locator(".card .tiles .tile").count(),
        4 * cards.length,
        "four tiles per card",
      );
      assert(
        (await page.locator(".card svg.spark path").count()) >= 2,
        "sparklines",
      );
      await page.click('#view button[data-v="archive"]');
      await page.waitForFunction(() =>
        /NIFTY_VWMA/.test(document.getElementById("out").textContent),
      );
      assert.equal(
        await page.locator(".card .vchip.DROP").count(),
        1,
        "the archived loser is DROP",
      );
      await page.click('#view button[data-v="table"]');
      await page.waitForSelector("table tbody tr");
      const all = await page.locator("tbody tr").count();
      await page.check("#onlyKeep");
      assert(
        (await page.locator("tbody tr").count()) < all,
        "only KEEP filters the table",
      );
      await page.uncheck("#onlyKeep");
      await page.fill("#q", "vwma");
      assert.equal(await page.locator("tbody tr").count(), 1, "search by name");
      await page.fill("#q", "");
      await page.click('#view button[data-v="form"]');
      await page.waitForSelector(".fr");
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        `setups ${label}: horizontal scroll`,
      );
      await page.click('#view button[data-v="cards"]');
      await page.waitForSelector(".card");
      await page.screenshot({
        path: path.join(OUT, `setups-${label}.png`),
        fullPage: true,
      });
      await ctx.close();
    }

    // ---------------- Rulebook lab ----------------
    for (const [label, viewport] of [
      ["desktop", { width: 1366, height: 900 }],
      ["mobile", { width: 390, height: 844 }],
    ]) {
      const ctx = await browser.newContext({
        viewport,
        colorScheme: "dark",
        httpCredentials: { username: "op", password: "pw" },
      });
      const page = await ctx.newPage();
      page.on("pageerror", (e) =>
        problems.push(`rulebook ${label} pageerror: ${e.message}`),
      );
      await page.goto(`${BASE}/rulebook?mode=live&days=all`);
      await page.waitForSelector(".head .big");
      assert(
        /no change/.test(await page.textContent(".head")),
        "as traded: no change",
      );
      assert(
        /0 of \d+ legs skipped/.test(await page.textContent(".sub")),
        "nothing skipped as traded",
      );
      assert(
        (await page.locator("#desks input").count()) >= 3,
        "desk checkboxes",
      );
      await page.click('#presets button:has-text("Morning only")');
      await page.waitForFunction(
        () =>
          document.getElementById("stop_from").value === "12:00" &&
          !/no change/.test(document.querySelector(".head").textContent),
      );
      assert(
        /^[1-9]\d* of \d+ legs skipped/.test(
          (await page.textContent(".sub")).trim(),
        ),
        "morning only skips afternoon legs",
      );
      assert(
        (await page.locator("#presets .chip.on").count()) === 1,
        "preset highlighted",
      );
      assert.equal(
        await page.locator(".tile").count(),
        6,
        "six comparison tiles",
      );
      assert(
        (await page.locator("svg.chart path.rl").count()) === 1,
        "cumulative chart",
      );
      await page.fill("#max_legs", "2");
      await page.waitForFunction(() => /max_legs=2/.test(location.search));
      await page.click('#replay button[data-v="alone"]');
      await page.waitForFunction(
        () =>
          document.querySelector("#replay button.on") &&
          document.querySelector("#replay button.on").getAttribute("data-v") ===
            "alone",
      );
      assert(
        (await page.locator("tbody tr").count()) >= 3,
        "every setting rows",
      );
      await page.click("#desksNone");
      await page.waitForFunction(
        () =>
          (/^\s*\d+ of \d+ legs skipped/.test(
            document.querySelector(".sub").textContent,
          ) &&
            document.querySelector(".head .big").textContent.trim() === "—") ||
          /₹0/.test(document.querySelector(".head .big").textContent),
      );
      await page.click("#saveMine");
      assert(
        (await page
          .locator('#presets button[data-p="mine"]:not([disabled])')
          .count()) === 1,
        "your rulebook saved",
      );
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        `rulebook ${label}: horizontal scroll`,
      );
      await page.click("#reset");
      await page.click('#presets button:has-text("Tilt guard")');
      await page.waitForFunction(
        () => document.getElementById("tilt").value === "3",
      );
      await page.waitForTimeout(400);
      await page.screenshot({
        path: path.join(OUT, `rulebook-${label}.png`),
        fullPage: true,
      });
      await ctx.close();
    }

    // ---------------- The clock ----------------
    for (const [label, viewport] of [
      ["desktop", { width: 1366, height: 900 }],
      ["mobile", { width: 390, height: 844 }],
    ]) {
      const ctx = await browser.newContext({
        viewport,
        colorScheme: "dark",
        httpCredentials: { username: "op", password: "pw" },
      });
      const page = await ctx.newPage();
      page.on("pageerror", (e) =>
        problems.push(`clock ${label} pageerror: ${e.message}`),
      );
      await page.goto(`${BASE}/clock?mode=live&days=all&by=entry`);
      await page.waitForSelector("#dial .w");
      assert.equal(
        await page.locator("#dial .w").count(),
        13,
        "thirteen slots on the dial",
      );
      assert.equal(await page.locator(".sl").count(), 13, "slot list");
      assert(
        /best half-hour/.test(await page.textContent(".ins")),
        "best slot insight",
      );
      assert(
        /legs · \d+ trading days/.test(await page.textContent("#count")),
        "count line",
      );
      const before = await page.textContent("#c1");
      await page.hover('#dial .w[data-i="6"]');
      assert.equal(
        await page.textContent("#c1"),
        "12:15–12:45",
        "hover shows the slot: " + before,
      );
      assert.equal(
        await page.locator(".heat .c").count(),
        65,
        "weekday x slot grid",
      );
      assert(
        (await page.locator("svg.curve path.ln").count()) === 1,
        "stop-entering curve",
      );
      await page.click('#by button[data-v="exit"]');
      await page.waitForFunction(() =>
        /by exit time/.test(document.querySelector("#out h2").textContent),
      );
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        `clock ${label}: horizontal scroll`,
      );
      await page.screenshot({
        path: path.join(OUT, `clock-${label}.png`),
        fullPage: true,
      });
      await ctx.close();
    }

    // ---------------- Signal funnel ----------------
    for (const [label, viewport] of [
      ["desktop", { width: 1366, height: 900 }],
      ["mobile", { width: 390, height: 844 }],
    ]) {
      const ctx = await browser.newContext({
        viewport,
        colorScheme: "dark",
        httpCredentials: { username: "op", password: "pw" },
      });
      const page = await ctx.newPage();
      page.on("pageerror", (e) =>
        problems.push(`funnel ${label} pageerror: ${e.message}`),
      );
      await page.goto(`${BASE}/funnel?mode=live&range=30`);
      await page.waitForSelector(".fn .tr");
      assert.equal(
        await page.locator(".fn .tr").count(),
        6,
        "six funnel stages",
      );
      assert.equal(await page.locator(".tile").count(), 6, "funnel tiles");
      assert((await page.locator(".desk").count()) >= 3, "desk by desk bars");
      const leaks = await page.$$eval("table tbody tr td:nth-child(2)", (els) =>
        els.map((e) => e.textContent),
      );
      assert(
        leaks.includes("Margin estimate refreshing") &&
          leaks.includes("Broker: insufficient funds"),
        "leak labels: " + leaks.join(" | "),
      );
      assert(
        /Safety snapshot stale/.test(await page.textContent("#out")),
        "policy blocks counted",
      );
      assert((await page.locator(".miss").count()) >= 5, "recent misses");
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        `funnel ${label}: horizontal scroll`,
      );
      await page.screenshot({
        path: path.join(OUT, `funnel-${label}.png`),
        fullPage: true,
      });
      await ctx.close();
    }

    // ---------------- Record page ----------------
    for (const [label, viewport] of [
      ["desktop", { width: 1366, height: 900 }],
      ["mobile", { width: 390, height: 844 }],
    ]) {
      const ctx = await browser.newContext({
        viewport,
        colorScheme: "dark",
        httpCredentials: { username: "op", password: "pw" },
      });
      const page = await ctx.newPage();
      page.on("pageerror", (e) =>
        problems.push(`record ${label} pageerror: ${e.message}`),
      );
      await page.goto(`${BASE}/record?mode=live&range=all`);
      await page.waitForSelector(".tile");
      assert.equal(
        await page.locator(".tile").count(),
        5,
        "session, result, CE vs PE, high/low, capital",
      );
      assert(
        (await page.locator("svg.curve path").count()) >= 2,
        "equity curve",
      );
      assert((await page.locator(".day").count()) >= 5, "day by day cards");
      assert(
        /By entry premium/.test(await page.textContent("#out")) &&
          (await page.locator(".ec").count()) >= 6,
        "premium bands and symbols",
      );
      assert(
        /×/.test(await page.textContent(".lev .big")),
        "leverage multiplier",
      );
      await page.selectOption("#strategy", "EXISTING");
      await until(page, () =>
        /Nifty Quick Scalp/.test(document.getElementById("sub").textContent),
      );
      assert(
        /strategy=EXISTING/.test(page.url()),
        "the selection is in the URL",
      );
      await page.click('#mode [data-v="paper"]');
      await until(
        page,
        () =>
          /No paper trades/.test(document.getElementById("out").textContent) ||
          !!document.querySelector(".tile"),
      );
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        `record ${label}: horizontal scroll`,
      );
      await page.screenshot({
        path: path.join(OUT, `record-${label}.png`),
        fullPage: true,
      });
      await ctx.close();
    }

    // ---------------- Strategy page ----------------
    for (const [label, viewport] of [
      ["desktop", { width: 1366, height: 900 }],
      ["mobile", { width: 390, height: 844 }],
    ]) {
      const ctx = await browser.newContext({
        viewport,
        colorScheme: "dark",
        httpCredentials: { username: "op", password: "pw" },
      });
      const page = await ctx.newPage();
      page.on("pageerror", (e) =>
        problems.push(`strategy ${label} pageerror: ${e.message}`),
      );
      page.on("console", (m) => {
        if (
          m.type() === "error" &&
          !/status of 422|status of 40/.test(m.text())
        )
          problems.push(`strategy ${label} console: ${m.text()}`);
      });
      await page.goto(`${BASE}/strategy`);
      await page.waitForSelector(".dep");
      assert.equal(await page.locator(".dep").count(), 5);
      assert(
        /5 of 6 active · 2 of 3 live/.test(await page.textContent("#cap")),
      );
      // Landscape view: full width, deployments in a grid, new-deployment form collapsed
      await page.evaluate(() => {
        localStorage.removeItem("strategy-layout");
        localStorage.removeItem("strategy-new-collapsed");
      });
      await page.click("#layout [data-l=landscape]");
      const cols = await page.evaluate(
        () =>
          getComputedStyle(
            document.getElementById("list"),
          ).gridTemplateColumns.split(" ").length,
      );
      assert(
        label === "desktop" ? cols >= 2 : cols === 1,
        `${label}: landscape grid columns ${cols}`,
      );
      assert(
        await page.evaluate(() =>
          document.getElementById("newPanel").classList.contains("collapsed"),
        ),
        "form collapsed in landscape",
      );
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        `strategy ${label}: landscape horizontal scroll`,
      );
      await page.click("#layout [data-l=portrait]");
      assert.equal(
        await page.evaluate(() =>
          document.body.classList.contains("landscape"),
        ),
        false,
      );
      assert(
        /Shares one entry order with: N2 live · fixed 10 pts/.test(
          await page
            .locator(".dep[data-id=NIFTY_N25_INDEX_CONSENSUS]")
            .textContent(),
        ),
        "combined-entry group shown",
      );
      // parameter form is generated from the server schema and prefilled from the live strategy
      assert.equal(await page.locator("#newFields [data-k]").count(), 13); // Quick Scalp fields (incl. ST final / partial exits)
      assert.equal(await page.inputValue("#new_entry_lots"), "3"); // from existing_strategy.trade_controls
      await page.check("input[name=type][value=N2]");
      assert.equal(await page.locator("#newFields [data-k]").count(), 18); // N2 fields (incl. target delta)
      assert(
        await page
          .locator("#newFields [data-k=target_premium]")
          .evaluate((e) => e.closest(".field").hidden),
        "premium fields hidden for ATM",
      );
      // lots 0 = size from available funds: the % field appears only then
      assert(
        await page
          .locator("#newFields [data-k=funds_percent]")
          .evaluate((e) => e.closest(".field").hidden),
        "funds % hidden for fixed lots",
      );
      await page.fill("#new_entry_lots", "0");
      assert(
        !(await page
          .locator("#newFields [data-k=funds_percent]")
          .evaluate((e) => e.closest(".field").hidden)),
        "funds % shown for 0 lots",
      );
      await page.fill("#new_entry_lots", "2");
      await page.selectOption("#newFields [data-k=strike_mode]", "PREMIUM");
      assert(
        !(await page
          .locator("#newFields [data-k=target_premium]")
          .evaluate((e) => e.closest(".field").hidden)),
        "premium fields shown",
      );
      // Sensex ST: N2's form on Sensex, with delta strike selection
      await page.check("input[name=type][value=ST_SENSEX]");
      assert.equal(
        await page.locator("#newFields [data-k]").count(),
        18,
        "Sensex ST has the N2 fields",
      );
      await page.selectOption("#newFields [data-k=strike_mode]", "DELTA");
      const hidden = (key) =>
        page
          .locator(`#newFields [data-k=${key}]`)
          .evaluate((e) => e.closest(".field").hidden);
      assert(
        !(await hidden("target_delta")) &&
          !(await hidden("premium_use")) &&
          (await hidden("target_premium")),
        "DELTA shows target delta and its use, not the premium target",
      );
      assert(
        /Sensex 3m Supertrend/.test(await page.textContent("#newFields")),
        "Sensex wording in the help",
      );
      await page.check("input[name=type][value=QS_NIFTY]");
      await page.check("input[name=mode][value=live]");
      assert.equal(await page.textContent("#deploy"), "Deploy to LIVE");
      await page.check("input[name=mode][value=paper]");

      // validation errors from the server are shown, not swallowed
      await page.fill("#name", "Bad lots");
      await page.fill("#new_entry_lots", "0");
      await page.click("#deploy");
      await page.waitForSelector("#newErr.on");
      assert(/Lots must be between/.test(await page.textContent("#newErr")));
      // empty name is caught client-side
      await page.fill("#name", "");
      await page.click("#deploy");
      assert(
        /Give the deployment a name/.test(await page.textContent("#newErr")),
      );

      // successful deploy -> appears paused in the list
      await page.fill("#name", "My new scalp");
      await page.fill("#new_entry_lots", "2");
      await page.click("#deploy");
      await page.waitForSelector("#newOk.on");
      await until(page, () => document.querySelectorAll(".dep").length === 6);
      const fresh = page.locator(".dep", { hasText: "My new scalp" });
      assert(/PAUSED/.test(await fresh.textContent()));
      await fresh.locator("[data-a=start]").click();
      await until(page, () =>
        [...document.querySelectorAll(".dep")].some(
          (d) =>
            /My new scalp/.test(d.textContent) &&
            d.querySelector("[data-a=pause]"),
        ),
      );

      // edit parameters in place
      await fresh.locator("[data-a=edit]").click();
      await fresh.locator("[data-edit] [data-k=entry_lots]").fill("5");
      await fresh.locator("[data-a=save]").click();
      await until(page, () =>
        [...document.querySelectorAll(".dep")].some(
          (d) =>
            /My new scalp/.test(d.textContent) &&
            /Lots\s*5/.test(d.textContent),
        ),
      );

      // retire needs a second, explicit click
      await fresh.locator("[data-a=retire]").click();
      assert.equal(
        await page.locator(".dep").count(),
        6,
        "first click only arms the button",
      );
      assert(
        /Confirm retire/.test(
          await fresh.locator("[data-a=retire]").textContent(),
        ),
      );
      await fresh.locator("[data-a=retire]").click();
      await until(page, () => document.querySelectorAll(".dep").length === 5);
      assert(/Retired \([1-9]\)/.test(await page.textContent("#retiredSum")));

      // filters: book chips with counts, active-filter chips, count, search, cards / table switch
      assert(
        /5 of 5 deployments/.test(await page.textContent("#fActive")),
        "count with no filters",
      );
      assert(
        /Live\s*2/i.test(await page.textContent("#fBook")),
        "live count on the chip",
      );
      await page.click("#fBook button[data-v=live]");
      await until(
        page,
        () => document.querySelectorAll("#list .dep").length === 2,
      );
      assert(
        /BOOK\s*Live/.test(await page.textContent("#fActive")) &&
          /2 of 5 deployments/.test(await page.textContent("#fActive")),
        "active chip and count",
      );
      await page.click("#fView button[data-v=table]");
      await page.waitForSelector(".dtable tbody tr.dep");
      assert.equal(
        await page.locator(".dtable tbody tr.dep").count(),
        2,
        "table rows follow the filter",
      );
      const firstRow = page.locator(".dtable tbody tr.dep").first();
      await firstRow.locator("[data-a=edit]").click();
      await page.waitForSelector(".dtable tr.editrow [data-edit] [data-k]");
      await page
        .locator(".dtable tbody tr.dep")
        .first()
        .locator("[data-a=edit]")
        .click();
      await until(page, () => !document.querySelector(".dtable tr.editrow"));
      await page.click("#fActive button[data-clear=book]");
      await until(
        page,
        () => document.querySelectorAll(".dtable tbody tr.dep").length === 5,
      );
      await page.fill("#fQ", "fixed 10");
      await until(
        page,
        () => document.querySelectorAll(".dtable tbody tr.dep").length === 1,
      );
      await page.click("#fActive button[data-clear=all]");
      await until(
        page,
        () => document.querySelectorAll(".dtable tbody tr.dep").length === 5,
      );
      assert.equal(
        await page.inputValue("#fQ"),
        "",
        "clear all empties the search",
      );
      await page.click("#fState button[data-v=paused]");
      const pausedN = Number(
        (await page.textContent("#fState button[data-v=paused] b")).trim(),
      );
      await until(
        page,
        (n) => document.querySelectorAll(".dtable tbody tr.dep").length === n,
        pausedN,
      );
      assert.equal(
        await page.evaluate(
          () => JSON.parse(localStorage.getItem("strategy-filters")).view,
        ),
        "table",
        "view remembered",
      );
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        `strategy ${label}: table horizontal scroll`,
      );
      await page.screenshot({
        path: path.join(OUT, `strategy-table-${label}.png`),
        fullPage: true,
      });
      await page.click("#fActive button[data-clear=all]");
      await page.click("#fView button[data-v=cards]");
      await until(
        page,
        () => document.querySelectorAll("#list article.dep").length === 5,
      );
      assert.equal(
        await page.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
        false,
        `strategy ${label}: horizontal scroll`,
      );
      await page.screenshot({
        path: path.join(OUT, `strategy-${label}.png`),
        fullPage: true,
      });
      await ctx.close();
    }
  } finally {
    await browser.close();
  }
  if (problems.length) {
    console.error("PROBLEMS:\n" + problems.join("\n"));
    process.exit(1);
  }
  console.log("Updated Dashboard and Strategy pages OK");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
