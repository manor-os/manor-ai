import { expect, test, type Page } from "@playwright/test";

/* The new-user path: a new account sees things it can start with, the
 * marketplace leads with "make your own", Tasks joins the sidebar only once
 * there is work, and Feedback is one click away in every header. */

const USER_ID = "user-new-path-e2e";
const ENTITY_ID = "entity-new-path-e2e";

function listing(slug: string, title: string) {
  return {
    id: `bp-${slug}`,
    slug,
    title,
    summary: `${title} summary`,
    tags: ["production"],
    status: "published",
    is_owner: false,
    price_cents: 0,
    install_count: 0,
    content_version: 1,
    cover_image_url: `/blueprints/covers/${slug}.webp`,
    showcase_assets: [],
  };
}

const LISTINGS = [
  listing("recording-shorts-v1", "Long Video to Shorts"),
  listing("solo-content-distribution-studio-v1", "OPC Content Studio"),
  listing("creative-podcast-v1", "AI Podcast Studio"),
  listing("product-video-studio-v1", "Product Video Studio"),
  listing("creative-carousel-agent-v1", "Illustrated Carousel Studio"),
];

type Guess = { category: string; label: string; detail?: string; prompt: string } | null;
type Suggestion = {
  blueprint_id: string | null;
  title: string;
  reason: string;
  brief: string;
  outline?: { work: string; crew: string; know: string; ask: string };
};

async function mockApp(
  page: Page,
  {
    tasks = 0,
    business = null,
    suggestions = {},
    goalOptions = [],
  }: { tasks?: number; business?: Guess; suggestions?: Record<string, Suggestion[]>; goalOptions?: string[] } = {},
) {
  const tickets: Array<{ subject: string; body: string }> = [];
  const pageErrors: Error[] = [];
  // The goal the person picked, and each Workspace draft started from a suggestion.
  let goal = "";
  const drafts: Array<{ initial_brief?: string; draft_id?: string }> = [];
  page.on("pageerror", (error) => pageErrors.push(error));

  await page.route("**/config", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      deployment_mode: "cloud",
      environment: "e2e",
      email_enabled: false,
      fs_enabled: false,
      ai_credits_unlimited: true,
      support_tickets_enabled: true,
    }),
  }));

  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const { pathname, searchParams } = new URL(request.url());
    const json = (body: unknown) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });

    if (pathname === "/api/v1/auth/me") {
      return json({
        id: USER_ID,
        username: "new-path",
        display_name: "New Path",
        email: "new-path@example.test",
        entity_id: ENTITY_ID,
        role: "owner",
        locale: "en",
      });
    }
    if (pathname === "/api/v1/blueprints") return json(LISTINGS);
    if (pathname === "/api/v1/workspace-drafts/recommendations") {
      return json({
        status: "ready",
        items: suggestions[goal] ?? [],
        sources: suggestions[goal]?.length ? ["public_web"] : [],
        business,
        goal,
        goal_options: goalOptions,
      });
    }
    if (pathname === "/api/v1/workspace-drafts/stream" && request.method() === "POST") {
      const body = request.postDataJSON();
      drafts.push(body);
      const reply = "Who reads your posts most?";
      const draft = {
        id: body.draft_id, entity_id: ENTITY_ID, user_id: USER_ID, status: "active", fields: {}, missing: [],
        ready: false, suggested_blueprint: null, applied_blueprint_id: null, finalized_workspace_id: null,
        finalized_at: null, created_at: null, updated_at: null,
        messages: [{ role: "user", content: body.initial_brief }, { role: "assistant", content: reply }],
      };
      return route.fulfill({
        status: 201,
        contentType: "text/event-stream",
        body: [
          `event: start\ndata: ${JSON.stringify({ draft_id: body.draft_id, mode: "create" })}\n\n`,
          `event: token\ndata: ${JSON.stringify({ content: reply })}\n\n`,
          `event: done\ndata: ${JSON.stringify({ reply, draft })}\n\n`,
        ].join(""),
      });
    }
    if (pathname === "/api/v1/workspaces") return json([]);
    if (pathname === "/api/v1/tasks") {
      return json({ items: [], total: searchParams.get("limit") === "1" ? tasks : 0 });
    }
    if (pathname === "/api/v1/support/unread-count") return json({ count: 0 });
    if (pathname === "/api/v1/support/tickets" && request.method() === "POST") {
      tickets.push(request.postDataJSON());
      return json({ id: "ticket-1", subject: "x", status: "open", messages: [] });
    }
    if (pathname === "/api/v1/notifications") return json({ items: [], total: 0, unread_count: 0 });
    if (pathname.startsWith("/api/v1/platform/announcements")) return json([]);
    if (pathname.startsWith("/api/v1/admin/preferences")) {
      if (request.method() === "PUT") {
        const body = request.postDataJSON();
        if ("business_goal" in body) goal = String(body.business_goal || "");
      }
      return json({ business_goal: goal });
    }
    if (
      pathname === "/api/v1/agents" ||
      pathname === "/api/v1/chat/conversations" ||
      pathname === "/api/v1/chat/flow-entrypoints" ||
      pathname === "/api/v1/auth/users" ||
      pathname === "/api/v1/auth/users/directory" ||
      pathname === "/api/v1/people/directory" ||
      pathname === "/api/v1/staff" ||
      pathname === "/api/v1/staff/roles"
    ) {
      return json([]);
    }
    return json({ items: [], total: 0 });
  });

  await page.addInitScript(() => {
    window.localStorage.setItem("manor_token", "e2e-token");
    window.localStorage.setItem("manor_locale", "en");
    window.localStorage.setItem("manor_tour_completed", "true");
    window.localStorage.setItem("manor_consent_v1", JSON.stringify({
      v: 1,
      ts: "2026-11-27T00:00:00.000Z",
      locale: "en",
      categories: { functional: false, analytics: false, marketing: false },
    }));
  });

  return { tickets, pageErrors, drafts, goal: () => goal };
}

test("a new account sees what it can start with, chosen by its business", async ({ page }) => {
  const state = await mockApp(page);
  await page.goto("/chat");

  const shelf = page.getByRole("region", { name: "Ready to use" });
  await expect(shelf.getByText("OPC Content Studio and Distribution")).toBeVisible();
  await expect(shelf.getByText("Long Video to Shorts")).toBeVisible();

  await page.getByRole("button", { name: "Online store" }).click();
  const store = page.getByRole("region", { name: "Ready to use for online stores" });
  await expect(store.getByText("Connect your Shopify store")).toBeVisible();
  await expect(store.getByRole("link", { name: "Connect your Shopify store" }).last())
    .toHaveAttribute("href", "/integrations?provider=shopify");
  await expect(store.getByText("Product Video Studio")).toBeVisible();
  expect(state.pageErrors).toEqual([]);
});

test("a guess at the business leads the chips and chooses the shelf", async ({ page }) => {
  await mockApp(page, {
    business: { category: "ecommerce", label: "Bike shop", prompt: "I build and sell bicycles, and" },
  });
  await page.goto("/chat");

  const chips = page.locator(".manor-welcome-chip");
  await expect(chips.first()).toHaveText("Bike shop");
  // The guess stands in for the general "Online store" chip.
  await expect(page.getByRole("button", { name: "Online store" })).toHaveCount(0);
  const shelf = page.getByRole("region", { name: "Ready to use for Bike shop" });
  await expect(shelf.getByText("Connect your Shopify store")).toBeVisible();

  await chips.first().click();
  await expect(page.locator(".chat-composer [contenteditable='true']").first()).toContainText("I build and sell bicycles, and");
});

test("an empty Workspaces page offers the same starters, led by the guess", async ({ page }) => {
  await mockApp(page, {
    business: { category: "ecommerce", label: "Bike shop", prompt: "I build and sell bicycles, and" },
  });
  await page.goto("/workspaces");
  const shelf = page.getByRole("region", { name: "Ready to use for Bike shop" });
  await expect(shelf.getByText("Connect your Shopify store")).toBeVisible();
  await expect(page.getByRole("button", { name: "Add Workspace" })).toBeVisible();
});

test("a new Workspace asks for the goal and suggests for the business and that goal", async ({ page }) => {
  const posts: Suggestion = {
    blueprint_id: null,
    title: "Weekly posts",
    reason: "Office workers nearby find cafes on Instagram, and yours is not there yet",
    brief: "Write three Instagram posts a week about our pour-over, and show me before posting",
    outline: { work: "Three posts a week", crew: "A writer and a designer", know: "Your menu and photos", ask: "Before each post goes out" },
  };
  const state = await mockApp(page, {
    business: { category: "food", label: "a specialty cafe", detail: "next to offices, known for pour-over", prompt: "I run a cafe and" },
    goalOptions: ["More new guests", "Regulars come back"],
    suggestions: {
      "": [{ ...posts, reason: "Cafes like yours post weekly" }],
      "More new guests": [
        posts,
        { blueprint_id: "bp-creative-carousel-agent-v1", title: "", reason: "Show the signature pour-over in one set of pictures", brief: "Install the carousel studio" },
      ],
    },
  });
  await page.goto("/workspaces/new");

  await expect(page.getByText("It looks like you run a specialty cafe: next to offices, known for pour-over.")).toBeVisible();
  await page.getByRole("button", { name: "More new guests" }).click();
  await expect.poll(state.goal).toBe("More new guests");

  // The suggestions answer the goal, each with its reason.
  const shelf = page.getByRole("region", { name: "For More new guests, start with these" });
  await expect(shelf.getByText(posts.reason)).toBeVisible();
  await expect(shelf.getByText("Show the signature pour-over in one set of pictures")).toBeVisible();
  // What the marketplace has comes first; the Workspace to build from scratch takes the last place.
  const cards = shelf.locator(".manor-welcome-shelf-card");
  await expect(cards).toHaveCount(3);
  await expect(cards.first()).toContainText("Show the signature pour-over in one set of pictures");
  await expect(cards.last()).toContainText(posts.reason);
  await expect(page.getByText("the goal you picked, “More new guests”", { exact: false })).toBeVisible();

  // Choosing one says how it would run and puts its words in the composer.
  await shelf.locator(".manor-welcome-shelf-copy", { hasText: "Weekly posts" }).click();
  await expect(page.getByText("Once made, “Weekly posts” works like this:")).toBeVisible();
  await expect(page.getByText("Before each post goes out")).toBeVisible();
  await expect(page.locator(".draft-chat").getByRole("textbox")).toContainText(posts.brief);

  // "Do this" starts the Workspace from those words.
  await shelf.getByRole("button", { name: "Do this Weekly posts" }).click();
  await expect.poll(() => state.drafts[0]?.initial_brief).toBe(posts.brief);
});

test("Tasks stays out of the sidebar until there is work to follow", async ({ page }) => {
  await mockApp(page, { tasks: 0 });
  await page.goto("/chat");
  await expect(page.getByRole("link", { name: "Workspaces" }).first()).toBeVisible();
  await expect(page.locator("[data-tour='nav-tasks']")).toHaveCount(0);
});

test("Tasks joins the sidebar with a one-time hint once work starts", async ({ page }) => {
  await mockApp(page, { tasks: 1 });
  await page.goto("/chat");
  await expect(page.locator("[data-tour='nav-tasks']")).toBeVisible();
  const hint = page.getByRole("region", { name: "Tasks are here now" });
  await expect(hint).toBeVisible();
  await hint.getByRole("button", { name: "Got it" }).click();
  await expect(hint).toHaveCount(0);
  await expect(page.locator("[data-tour='nav-tasks']")).toBeVisible();
});

test("Feedback in the chat header sends a support ticket with the page it came from", async ({ page }) => {
  const state = await mockApp(page);
  await page.goto("/chat");
  await page.getByRole("button", { name: "Feedback" }).click();
  const form = page.getByRole("dialog", { name: "Feedback" });
  await form.getByLabel("What got in your way, or what do you want?").fill("I can't find my video");
  await form.getByRole("button", { name: "Send" }).click();
  await expect(form.getByText("Got it, thank you")).toBeVisible();
  expect(state.tickets).toHaveLength(1);
  expect(state.tickets[0].subject).toBe("I can't find my video");
  expect(state.tickets[0].body).toContain("Page: /chat");
});

test("the marketplace opens with making your own and tells listings apart", async ({ page }) => {
  await mockApp(page);
  await page.goto("/workspaces?view=marketplace");
  const makeOwn = page.locator(".market-make-own");
  await expect(makeOwn.getByText("Turn how you work into an App")).toBeVisible();
  await expect(makeOwn.getByRole("link", { name: "Start" })).toHaveAttribute("href", "/workspaces/new");
  const shorts = page.locator(".blueprint-marketplace-card-item", { hasText: "Long Video to Shorts" }).first();
  await expect(shorts.getByText("Vertical", { exact: true })).toBeVisible();
  await expect(shorts.getByText("A narrated video")).toBeVisible();
  await expect(page.getByRole("button", { name: "Feedback" })).toBeVisible();
});
