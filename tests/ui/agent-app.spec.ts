import { test, expect } from "../../src/frontend/node_modules/@playwright/test";
import { boardFixture, session } from "./fixtures";

for (const [scenario, route] of [
  ["open task", "#home"],
  ["completed task awaiting closure", "#home"],
  ["closed tasks only", "#workspace/CIS"],
  ["no available workspace", "#workspaces"],
] as const) {
  test(`login routes to the correct page with ${scenario}`, async ({ page }) => {
    const board = boardFixture();
    board.defaultWorkspace = "CIS";
    board.tasks = board.tasks.slice(0, 1);
    if (scenario.includes("completed") || scenario.includes("closed")) board.tasks[0].status = "completed";
    if (scenario === "closed tasks only") board.tasks[0].closedAt = "2026-11-28T00:00:00Z";
    if (scenario === "no available workspace") {
      board.workspaces = [];
      board.tasks = [];
      board.defaultWorkspace = undefined;
    }
    let signedIn = false;
    await page.route("**/api/v1/**", (req) => {
      const path = new URL(req.request().url()).pathname;
      if (path.endsWith("/session")) {
        if (req.request().method() === "POST") signedIn = true;
        return req.fulfill({ json: signedIn ? session : { authenticated: false, capabilities: [] } });
      }
      return req.fulfill({ json: path.endsWith("/workbench") ? board : [] });
    });
    await page.goto("/#skills");
    await page.getByLabel("用户名", { exact: true }).fill("test-user");
    await page.getByLabel("密码", { exact: true }).fill("not-a-real-password");
    await page.getByRole("button", { name: "登录", exact: true }).click();
    await expect(page).toHaveURL(new RegExp(route + "$"));
    await expect(page.locator(".ps-role-pill")).toHaveText("测试工程师");
    await expect(page.getByRole("button", { name: "进入 Agent" })).toHaveCount(0);
    if (scenario === "completed task awaiting closure") {
      await expect(page.getByText("待关闭", { exact: true })).toBeVisible();
      await expect(page.getByText(board.tasks[0].title, { exact: true })).toBeVisible();
    }
  });
}

test("chat avatars and composer focus, with tools fixed below the workspace list", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  const board = boardFixture();
  board.workspaces = Array.from({ length: 12 }, (_, index) => ({
    ...board.workspaces[0], id: `W${index}`, name: `工作空间 ${index}`,
  }));
  board.tasks = [];
  board.defaultWorkspace = "W0";
  await page.route("**/api/v1/**", (req) => {
    const path = new URL(req.request().url()).pathname;
    if (path.endsWith("/messages") && req.request().method() === "POST") {
      return req.fulfill({ status: 422, json: { message: "模型暂时无法响应，请稍后重试。" } });
    }
    if (path.endsWith("/models/lifecycle")) return req.fulfill({ json: { models: {} } });
    if (path.endsWith("/models")) return req.fulfill({ json: {
      services: [{ id: "local", name: "本机", configured: true, enabled: true, protocol: "ollama" }],
      models: [{ id: "model", name: "本机模型", serviceId: "local", enabled: true, capabilities: ["chat"] }],
      defaults: { chat: "model" },
      tiers: {},
      backups: {},
    } });
    if (path.endsWith("/model")) return req.fulfill({ json: { model: "" } });
    return req.fulfill({ json: path.endsWith("/session") ? session : path.endsWith("/workbench") ? board
      : path.endsWith("/messages") ? [
        { id: "m1", role: "user", text: "整理待办" },
        { id: "m2", role: "assistant", text: "好的" },
      ] : [] });
  });
  await page.goto("/");
  const composer = page.getByLabel("发送给 Ivy", { exact: true });
  await composer.click();
  await expect(composer).toBeFocused();
  await expect(composer).toHaveCSS("outline-style", "none");
  await expect(composer).toHaveCSS("box-shadow", "none");
  const composerAvatar = page.locator(".workspace-composer-avatar");
  await expect(composerAvatar).toBeVisible();
  await expect(composerAvatar).toHaveText(session.user!.name[0]);
  const sidebarAvatar = page.locator(".ps-account .ps-avatar");
  for (const property of ["background-color", "border-radius", "width", "height"]) {
    await expect(composerAvatar).toHaveCSS(property, await sidebarAvatar.evaluate(
      (element, cssProperty) => getComputedStyle(element).getPropertyValue(cssProperty), property,
    ));
  }
  const form = page.locator(".ad-composer");
  const assistantPanel = page.locator(".workspace-conversation-intro .task-reminder-bubble");
  const assistantAvatar = page.locator(".workspace-conversation-intro .task-reminder-avatar");
  async function expectWorkspacePanelsAligned() {
    const input = (await form.boundingBox())!;
    const panel = (await assistantPanel.boundingBox())!;
    const ai = (await assistantAvatar.boundingBox())!;
    const user = (await composerAvatar.boundingBox())!;
    expect(input.x).toBeCloseTo(panel.x, 0);
    expect(input.width).toBeCloseTo(panel.width, 0);
    expect(ai.width).toBe(user.width);
    expect(ai.height).toBe(user.height);
    expect(ai.x + ai.width).toBeLessThan(panel.x);
    expect(user.x).toBeGreaterThan(input.x + input.width);
    expect(panel.x - (ai.x + ai.width)).toBeCloseTo(user.x - (input.x + input.width), 0);
  }
  const formBox = (await form.boundingBox())!;
  await expectWorkspacePanelsAligned();
  for (const role of ["user", "assistant"] as const) {
    const row = page.locator(`.ad-message.${role}`);
    const avatar = row.locator(role === "user" ? ".ps-avatar" : ".ad-message-avatar svg");
    await expect(avatar).toBeVisible();
    const avatarBox = (await avatar.boundingBox())!;
    const bubbleBox = (await row.locator(".workspace-message-bubble").boundingBox())!;
    expect(role === "user" ? avatarBox.x > bubbleBox.x : avatarBox.x < bubbleBox.x).toBe(true);
  }
  const inputBox = await composer.boundingBox();
  await composer.fill("保留这条未发送的消息");
  await page.getByRole("button", { name: "发送消息" }).click();
  await expect(page.getByRole("alert")).toHaveText("模型暂时无法响应，请稍后重试。");
  expect(await form.boundingBox()).toEqual(formBox);
  expect(await composer.boundingBox()).toEqual(inputBox);
  await expect(composer).toHaveValue("保留这条未发送的消息");
  await page.getByRole("button", { name: "关闭对话提示" }).click();
  await expect(page.getByRole("alert")).toHaveCount(0);
  const area = page.locator(".ps-workbench");
  const tools = page.locator(".ps-tools");
  const original = (await tools.boundingBox())!.y;
  const fourthWorkspace = (await page.locator(".ps-workspace-row").nth(3).boundingBox())!;
  expect(fourthWorkspace.y + fourthWorkspace.height).toBeLessThan(original);
  const toolsBox = (await tools.boundingBox())!;
  const lastTool = (await tools.locator(".ps-tool-item").last().boundingBox())!;
  expect(toolsBox.y + toolsBox.height - (lastTool.y + lastTool.height)).toBeCloseTo(lastTool.height);
  await area.evaluate((element) => { element.scrollTop = element.scrollHeight; });
  expect(await area.evaluate((element) => element.scrollTop)).toBeGreaterThan(0);
  expect((await tools.boundingBox())!.y).toBe(original);
  await page.getByRole("button", { name: "收起工作空间列表" }).click();
  expect((await tools.boundingBox())!.y).toBe(original);
  await page.setViewportSize({ width: 390, height: 844 });
  await expectWorkspacePanelsAligned();
});
test("production shell uses server data, not demo storage; completed tasks remain read-only", async ({
  page,
}) => {
  const board = boardFixture();
  board.tasks[0].status = "completed";
  board.tasks.forEach((task) => { task.closedAt = "2026-11-28T00:00:00Z"; });
  await page.addInitScript(() =>
    localStorage.setItem(
      "beivymate-agent-design-demo-v1",
      JSON.stringify({ tasks: [{ name: "不能显示的模拟任务" }] }),
    ),
  );
  await page.route("**/api/v1/session", (r) => r.fulfill({ json: session }));
  await page.route("**/api/v1/workbench", (r) =>
    r.fulfill({ json: { ...board, defaultWorkspace: board.workspaces[0].id } }),
  );
  await page.route("**/api/v1/notifications", (r) => r.fulfill({ json: [] }));
  await page.route("**/api/v1/tasks/*/runs", (r) => r.fulfill({ json: [] }));
  await page.route("**/api/v1/conversations/**", (r) =>
    r.fulfill({ json: [] }),
  );
  await page.goto("/");
  await expect(page.locator(".ad-header")).toContainText(
    board.workspaces[0].name,
  );
  await expect(page.locator("body")).not.toContainText("不能显示的模拟任务");
  await expect(page.locator(".ad-chat-main")).not.toContainText(
    board.tasks[0].title,
  );
  await page.getByRole("button", { name: "工作空间", exact: true }).click();
  await expect(
    page.getByText("已完成任务 · 查看历史或复制", { exact: true }),
  ).toHaveCount(0);
  // Completed-task deep links still preserve read-only history access.
  await page.evaluate((id) => {
    location.hash = `task/${id}`;
  }, board.tasks[0].id);
  await expect(page.getByRole("button", { name: "准备新运行" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "复制任务" })).toBeEnabled();
  await expect(page.getByRole("button", { name: "删除任务" })).toHaveCount(0);
});
test("manually closing a completed task unlocks its workspace", async ({ page }) => {
  const board = boardFixture();
  const task = board.tasks[0];
  task.status = "completed";
  task.allowedActions = ["close"];
  board.tasks = [task];
  await page.route("**/api/v1/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/actions")) {
      expect(route.request().postDataJSON()).toEqual({
        action: "close", expectedRevision: task.revision, reason: "已核对结果",
      });
      task.closedAt = "2026-12-07T05:00:00Z";
      task.allowedActions = [];
      return route.fulfill({ json: { id: task.id, closed: true } });
    }
    return route.fulfill({ json: path.endsWith("/session")
      ? { ...session, capabilities: [...session.capabilities, "task.manage"] }
      : path.endsWith("/workbench") ? board : [] });
  });
  const title = page.getByRole("heading", { name: board.workspaces[0].name, exact: true });
  const card = page.locator(".wcd-card").filter({ has: title });
  const edit = card.getByRole("button", { name: /编辑|配置/ });
  await page.goto("/#workspaces");
  await expect(edit).toBeDisabled();
  await page.goto(`/#task/${task.id}`);
  await page.getByRole("button", { name: "关闭任务", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "关闭任务" });
  await dialog.getByLabel("关闭说明（选填）").fill("已核对结果");
  await dialog.getByRole("button", { name: "确认关闭" }).click();
  await expect(page.locator(".ad-execution").getByText("已关闭", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "编辑任务" })).toBeDisabled();
  await expect(page.getByLabel("发送给 Ivy", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "工作空间", exact: true }).click();
  await expect(edit).toBeEnabled();
});

test("task detail and statistics use the task's own products and projects", async ({ page }) => {
  const board = boardFixture();
  board.tasks[0].products = ["门诊收费", "移动支付"];
  board.tasks[0].projects = ["二期试点"];
  board.tasks[1].products = ["住院收费"];
  await page.route("**/api/v1/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    return route.fulfill({ json: path.endsWith("/session") ? session : path.endsWith("/workbench") ? board : [] });
  });
  await page.goto(`/#task/${board.tasks[0].id}`);
  await expect(page.getByText("产品 · 门诊收费、移动支付", { exact: true })).toBeVisible();
  await expect(page.getByText("项目 · 二期试点", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "分析统计", exact: true }).click();
  const search = page.getByRole("searchbox", { name: "搜索统计任务" });
  const total = page.locator(".ad-metrics > div").first().locator("strong");
  await expect(total).toHaveText("2");
  await search.fill("二期");
  await expect(total).toHaveText("1");
  await search.fill("收费");
  await expect(total).toHaveText("2");
});

test("unavailable API cannot authenticate or create tasks", async ({
  page,
}) => {
  await page.route("**/api/**", (r) =>
    r.fulfill({ status: 503, json: { message: "服务未启动" } }),
  );
  await page.goto("/");
  await expect(
    page.getByRole("button", { name: "登录", exact: true }),
  ).toBeDisabled();
  await expect(page.locator(".ad-task-list")).toHaveCount(0);
});

test("HTML fallback is not treated as a successful API response", async ({
  page,
}) => {
  await page.route("**/api/**", (r) =>
    r.fulfill({
      status: 200,
      contentType: "text/html",
      body: "<html>frontend</html>",
    }),
  );
  await page.goto("/");
  await expect(page.getByRole("alert")).toContainText("后端接口未接通");
  await expect(
    page.getByRole("button", { name: "登录", exact: true }),
  ).toBeDisabled();
});
test("credentials go to the API, failed login never creates a browser session", async ({
  page,
}) => {
  let sent: unknown;
  await page.route("**/api/v1/session", (route) => {
    if (route.request().method() === "POST") {
      sent = route.request().postDataJSON();
      return route.fulfill({
        status: 401,
        json: { message: "账号或密码错误" },
      });
    }
    return route.fulfill({ json: { authenticated: false, capabilities: [] } });
  });
  await page.goto("/");
  await page.getByLabel("用户名").fill("test-user");
  await page.getByLabel("密码", { exact: true }).fill("not-a-real-password");
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("账号或密码错误");
  expect(sent).toEqual({
    username: "test-user",
    password: "not-a-real-password",
    role: "tester",
  });
  expect(
    await page.evaluate(() => sessionStorage.getItem("beivy-demo-session")),
  ).toBeNull();
  await expect(page.getByLabel("密码", { exact: true })).toHaveValue("");
});
