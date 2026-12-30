/**
 * 前端静态与契约回归测试（Node.js 无头校验，完全离线）：
 * 1. 检查 ES Module 语法无误；
 * 2. 校验 app.js 中引用的关键 DOM ID 全部存在于 index.html；
 * 3. 校验无任何外部 CDN 依赖（零 ECharts/字体 CDN 拖慢加载）；
 * 4. 校验文案遵循统计诚实红线，禁止“高胜率”“必涨”“多头期望”“稳赚”等误导词。
 */
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const { execFileSync } = require("child_process");

const root = path.resolve(__dirname, "..");
const htmlPath = path.join(root, "web", "index.html");
const appJsPath = path.join(root, "web", "js", "app.js");
const chartsJsPath = path.join(root, "web", "js", "charts.js");
const cssAppPath = path.join(root, "web", "styles", "app.css");
const cssTokensPath = path.join(root, "web", "styles", "tokens.css");

// 1. JS 语法检查（--check 支持 .js / ES Module 校验，通过 --input-type=module）
for (const jsFile of [chartsJsPath, appJsPath]) {
    const src = fs.readFileSync(jsFile, "utf8");
    execFileSync(process.execPath, ["--input-type=module", "--check"], { input: src, stdio: ["pipe", "pipe", "pipe"] });
}

const html = fs.readFileSync(htmlPath, "utf8");
const appJs = fs.readFileSync(appJsPath, "utf8");
const chartsJs = fs.readFileSync(chartsJsPath, "utf8");
const cssAll = fs.readFileSync(cssTokensPath, "utf8") + "\n" + fs.readFileSync(cssAppPath, "utf8");

// 2. 提取 HTML 全部 id="..."，核对 app.js 中所有 getElementById("...")
const htmlIds = new Set();
for (const m of html.matchAll(/\bid="([^"]+)"/g)) {
    htmlIds.add(m[1]);
}
const jsGetById = [...appJs.matchAll(/getElementById\("([^"]+)"\)/g)].map((m) => m[1]);
assert(jsGetById.length >= 25, `Expected >=25 DOM bindings in app.js, got ${jsGetById.length}`);
const missingIds = [...new Set(jsGetById)].filter((id) => !htmlIds.has(id));
assert.deepStrictEqual(missingIds, [], `DOM IDs referenced by app.js missing from index.html: ${missingIds.join(", ")}`);

// 3. 校验 4 个视图面板与对应 Tab 完整配对
for (const view of ["live", "watchlist", "radar", "settings"]) {
    assert(html.includes(`data-view="${view}"`), `Missing nav tab for view: ${view}`);
    assert(html.includes(`id="view-${view}"`), `Missing panel for view: ${view}`);
}

// 4. 校验零外部 CDN 链接（保证轻量离线/内网秒开）
assert(!/https?:\/\/[^\s"']*(cdn|unpkg|jsdelivr|googleapis|echarts)/i.test(html), "index.html must not depend on external CDNs");
assert(!/https?:\/\/[^\s"']*fonts\./i.test(cssAll), "CSS must not block on external web fonts");

// 5. 统计诚实性禁词红线
const allFrontText = [html, appJs, chartsJs].join("\n");
for (const forbidden of ["高胜率", "必涨", "多头期望", "稳赚", "保底收益", "翻倍牛股"]) {
    assert(!allFrontText.includes(forbidden), `Forbidden hype word found in frontend: ${forbidden}`);
}

// 6. 校验存在免责客观监测声明与安全转义函数
assert(html.includes("客观监测"), "Footer must clearly state objective monitoring disclaimer");
assert(appJs.includes("function esc("), "app.js must escape dynamic strings before innerHTML");
assert(appJs.includes("minuteReqSeq"), "app.js must guard async minute chart loads with a request sequence token");

// 7. 校验告警规则表单的 26 项指标与开关均配备鼠标悬浮说明徽标
const tipMatches = [...html.matchAll(/class="help-tip[^"]*"[^>]*data-tip="([^"]+)"/g)];
assert.strictEqual(tipMatches.length, 26, `Expected 26 rule hover tooltips, got ${tipMatches.length}`);
for (const [, text] of tipMatches) {
    assert(text.length >= 16, `Tooltip text too short: ${text}`);
}

// 8. 校验所有 <input type="number"> 不会触发 HTML5 步长错位（如 min=10 step=50 拒收 300）
const defaultRules = {
    ruleIndexRatio: 1.5,
    ruleIndexMinRet: 0.15,
    ruleIndexCumStep: 1.0,
    ruleMinRatio: 2.5,
    ruleMinAmtWan: 300.0,
    ruleRapidPct: 1.0,
    ruleRapidVol: 1.8,
    ruleDailyRatio: 2.0,
    ruleVwapRatio: 2.0,
    ruleRadarRatio: 2.2,
    ruleRadarAmtYi: 3.0,
    ruleCooldown: 15,
    rulePollSec: 25,
    ruleGlobalMovePct: 0.45,
    ruleGlobalVixMovePct: 3.0,
};
for (const m of html.matchAll(/<input\b[^>]*type="number"[^>]*>/g)) {
    const tag = m[0];
    const id = (tag.match(/\bid="([^"]+)"/) || [])[1];
    const stepAttr = (tag.match(/\bstep="([^"]+)"/) || [])[1];
    const minAttr = (tag.match(/\bmin="([^"]+)"/) || [])[1];
    const maxAttr = (tag.match(/\bmax="([^"]+)"/) || [])[1];
    if (id && id in defaultRules) {
        const val = defaultRules[id];
        if (minAttr !== undefined) assert(val >= Number(minAttr), `${id} default ${val} < min ${minAttr}`);
        if (maxAttr !== undefined) assert(val <= Number(maxAttr), `${id} default ${val} > max ${maxAttr}`);
        if (stepAttr && stepAttr !== "any") {
            const step = Number(stepAttr);
            const base = minAttr !== undefined ? Number(minAttr) : 0;
            const rem = Math.abs((val - base) / step - Math.round((val - base) / step));
            assert(rem < 1e-6, `${id} default ${val} violates HTML5 min=${base} step=${step}`);
        }
    }
}

console.log(`Frontend contract checks passed! (${new Set(jsGetById).size} DOM IDs, ${tipMatches.length} hover tips, all number input steps verified, zero CDN, zero hype wording)`);
