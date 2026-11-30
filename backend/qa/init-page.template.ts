// Playwright MCP `--init-page` for QA agent runs. The backend fills in __RULES__ and __LOG_PATH__
// for each run, so this is the same risky-endpoint list and mocks that Quick Scan uses.
//
// 1. Network guard: mocked endpoints are answered here; risky endpoints are aborted. Agents can't
//    route or unroute (the network capability isn't enabled), so they can't switch the guard off.
// 2. Recorder: console errors, page crashes, failed requests and 4xx/5xx responses are appended to
//    a JSONL log. Flow verdicts come from this log and Playwright checks, not from the model.
// 3. Action overlay (headed runs only, __SHOW_ACTIONS__): a cursor and a box around what the agent
//    clicks or types into, so someone watching the window can follow along.

type Rule = { url: string; method?: string | null };
type Mock = Rule & {
  status: number;
  body: string;
  headers: Record<string, string>;
};

const RULES: { mocks: Mock[]; risky: Rule[] } = __RULES__;
const LOG_PATH: string = __LOG_PATH__;
const SHOW_ACTIONS: boolean = __SHOW_ACTIONS__;

// Runs inside every page. Playwright's clicks are real mouse events but have no visible pointer,
// so this draws one. It never changes the app's own elements: it adds one aria-hidden element with
// a closed shadow root (kept out of the agent's page snapshots), ignores the pointer (so it can't
// change what gets clicked), waits for the first action (after hydration) before adding anything,
// and fades out after 2s idle so the agent's screenshots stay clean.
function showActionsOverlay() {
  if (window.top !== window) return;
  let host: HTMLElement | null = null;
  let cursor: HTMLElement;
  let box: HTMLElement;
  let label: HTMLElement;
  let idleTimer = 0;

  const ensure = () => {
    if (host?.isConnected) return;
    host = document.createElement("qa-agent-overlay");
    host.setAttribute("aria-hidden", "true");
    host.style.cssText =
      "position:fixed;inset:0;pointer-events:none;z-index:2147483647;transition:opacity .4s;";
    const root = host.attachShadow({ mode: "closed" });
    root.innerHTML = `<style>
      .cursor{position:fixed;left:0;top:0;width:18px;height:18px;margin:-11px 0 0 -11px;
        border-radius:50%;border:2px solid #ff2d55;background:rgba(255,45,85,.3);
        box-shadow:0 0 0 2px #fff;transition:transform .15s ease-out}
      .cursor.down{animation:press .5s ease-out}
      @keyframes press{0%{box-shadow:0 0 0 2px #fff,0 0 0 0 rgba(255,45,85,.7)}
        100%{box-shadow:0 0 0 2px #fff,0 0 0 22px rgba(255,45,85,0)}}
      .box{position:fixed;display:none;border:2px solid #ff2d55;border-radius:4px;
        background:rgba(255,45,85,.08)}
      .label{position:fixed;display:none;max-width:320px;overflow:hidden;text-overflow:ellipsis;
        white-space:nowrap;background:#ff2d55;color:#fff;font:600 12px/1.5 system-ui,sans-serif;
        padding:2px 8px;border-radius:4px}
    </style><div class="box"></div><div class="cursor"></div><div class="label"></div>`;
    cursor = root.querySelector(".cursor") as HTMLElement;
    box = root.querySelector(".box") as HTMLElement;
    label = root.querySelector(".label") as HTMLElement;
    (document.body ?? document.documentElement).appendChild(host);
  };

  const wake = () => {
    ensure();
    host!.style.opacity = "1";
    window.clearTimeout(idleTimer);
    idleTimer = window.setTimeout(() => {
      if (host) host.style.opacity = "0";
    }, 2000);
  };

  const describe = (el: Element) => {
    const named =
      el.getAttribute("aria-label") ||
      el.getAttribute("placeholder") ||
      el.getAttribute("name") ||
      (el as HTMLElement).innerText ||
      el.getAttribute("alt") ||
      "";
    const text = named.replace(/\s+/g, " ").trim().slice(0, 50);
    return text || el.tagName.toLowerCase();
  };

  const mark = (target: EventTarget | null, action: string) => {
    if (!(target instanceof Element)) return;
    wake();
    const r = target.getBoundingClientRect();
    Object.assign(box.style, {
      display: "block",
      left: `${r.left - 3}px`,
      top: `${r.top - 3}px`,
      width: `${r.width + 2}px`,
      height: `${r.height + 2}px`,
    });
    label.textContent = `${action} · ${describe(target)}`;
    Object.assign(label.style, {
      display: "block",
      left: `${Math.max(4, r.left - 3)}px`,
      top: `${r.top > 28 ? r.top - 26 : r.bottom + 6}px`,
    });
  };

  const opts = { capture: true, passive: true };
  const origin = (e: Event) => e.composedPath()[0] ?? e.target;
  window.addEventListener(
    "mousemove",
    (e) => {
      wake();
      cursor.style.transform = `translate(${e.clientX}px, ${e.clientY}px)`;
    },
    opts,
  );
  window.addEventListener(
    "mousedown",
    (e) => {
      wake();
      cursor.style.transform = `translate(${e.clientX}px, ${e.clientY}px)`;
      cursor.classList.remove("down");
      void cursor.offsetWidth; // restart the press animation
      cursor.classList.add("down");
      mark(origin(e), "click");
    },
    opts,
  );
  window.addEventListener("input", (e) => mark(origin(e), "type"), opts);
  // Only dropdowns: a text box also fires `change` when a click blurs it, which would relabel
  // the click with the box the agent just left.
  window.addEventListener(
    "change",
    (e) => {
      const t = origin(e);
      if (t instanceof HTMLSelectElement) mark(t, "select");
    },
    opts,
  );
  window.addEventListener(
    "keydown",
    (e) => {
      if (e.key.length > 1) mark(document.activeElement, `press ${e.key}`);
    },
    opts,
  );
}

function globToRegExp(pattern: string): RegExp {
  const escaped = pattern
    .split("*")
    .map((part) => part.replace(/[.+?^${}()|[\]\\]/g, "\\$&"))
    .join(".*");
  return new RegExp(`^${escaped}$`);
}

function matches(rule: Rule, url: string, method: string): boolean {
  if (rule.method && rule.method.toUpperCase() !== method.toUpperCase())
    return false;
  return globToRegExp(rule.url.replace(/\*\*/g, "*")).test(url);
}

export default async ({ page }: { page: any }) => {
  const fs = await import("node:fs");
  const log = (entry: Record<string, unknown>) => {
    try {
      fs.appendFileSync(
        LOG_PATH,
        JSON.stringify({ at: Date.now(), ...entry }) + "\n",
      );
    } catch {
      // The recorder must never break the page under test.
    }
  };

  const context = page.context();
  if (context.__qaGuardInstalled) return;
  context.__qaGuardInstalled = true;
  if (SHOW_ACTIONS) await context.addInitScript(showActionsOverlay);

  await context.route("**/*", async (route: any) => {
    const request = route.request();
    const url: string = request.url();
    const method: string = request.method();
    const mock = RULES.mocks.find((m) => matches(m, url, method));
    if (mock) {
      await route.fulfill({
        status: mock.status,
        body: mock.body,
        headers: mock.headers,
      });
      return;
    }
    if (RULES.risky.some((r) => matches(r, url, method))) {
      log({ type: "blocked", method, url });
      await route.abort("blockedbyclient");
      return;
    }
    await route.fallback();
  });

  const watch = (p: any) => {
    p.on("console", (msg: any) => {
      if (msg.type() === "error")
        log({ type: "console", text: msg.text(), page: p.url() });
    });
    p.on("pageerror", (err: any) =>
      log({ type: "pageerror", text: String(err), page: p.url() }),
    );
    p.on("requestfailed", (req: any) =>
      log({
        type: "requestfailed",
        method: req.method(),
        url: req.url(),
        resourceType: req.resourceType(),
        failure: req.failure()?.errorText,
      }),
    );
    p.on("response", (res: any) => {
      if (res.status() >= 400) {
        const req = res.request();
        log({
          type: "response",
          status: res.status(),
          method: req.method(),
          url: res.url(),
          resourceType: req.resourceType(),
        });
      }
    });
  };
  watch(page);
  context.on("page", watch);
};
