// 在模型开始执行前登记项目归属，并恢复任务自己的实际工作目录。
export default function workspaceSession(ctx, config) {
  const registered = new Set();
  ctx.on("agent/pre-step", async ({ agent }, next) => {
    if (agent.session.header.parentSession || registered.has(agent.id)) return next();
    const workspace = ctx.workspaceRegistry.get(config.workspaceId);
    if (!workspace) throw new Error("所选 DeepSeek 项目工作区已不存在，请重新派工");
    await workspace.attachSession(agent.id);
    await ctx.workingDirectory.set(agent, config.taskDirectory);
    registered.add(agent.id);
    process.stdout.write(JSON.stringify({
      type: "workspace",
      status: "attached",
      workspaceId: workspace.id,
      sessionId: agent.id,
      taskDirectory: ctx.workingDirectory.get(agent.session),
      workspaceRoot: ctx.sandboxPolicy.sessionWorkspaceRoot(agent.session),
    }) + "\n");
    return next();
  });
}

workspaceSession.inject = ["workspaceRegistry", "workingDirectory", "sandboxPolicy"];
