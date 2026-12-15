const failure = "WorkBuddy \u539F\u8D26\u53F7\u6A21\u578B\u76EE\u5F55\u4E0D\u53EF\u7528\uFF0C\u8BF7\u68C0\u67E5\u5BBF\u4E3B\u767B\u5F55\u72B6\u6001\u540E\u91CD\u8BD5\uFF1B\u672A\u53D1\u9001\u7528\u6237\u6D88\u606F\u3002";
const variants = ["lite", "builtin-lite", "reasoning", "vision", "longContext", "subagent"];
const efforts = ["minimal", "low", "medium", "high", "xhigh", "max"];
const numericFields = ["maxInputTokens", "maxOutputTokens", "maxAllowedSize", "temperature", "top_p", "top_k", "repetition_penalty"];
const booleanFields = ["supportsImages", "supportsReasoning", "supportsToolCall", "onlyReasoning", "disabledMultimodal", "canDisableThinking"];
function object(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error(failure);
  return value;
}
function text(value, limit = 256) {
  if (typeof value !== "string" || !value.trim() || value.length > limit || /[\u0000-\u001f]/.test(value)) throw new Error(failure);
  return value;
}
function modelId(value) {
  const id = text(value, 128);
  if (!/^[A-Za-z0-9][A-Za-z0-9_.:-]*$/.test(id)) throw new Error(failure);
  return id;
}
function number(value, positive = false) {
  if (typeof value !== "number" || !Number.isFinite(value) || (positive ? value <= 0 : value < 0)) throw new Error(failure);
  return value;
}
function boolean(value) {
  if (typeof value !== "boolean") throw new Error(failure);
  return value;
}
function nested(value) {
  const result = object(value);
  if (JSON.stringify(result).length > 4096) throw new Error(failure);
  return result;
}
function definition(value) {
  const source = object(value), result = { id: modelId(source.id), name: text(source.name) };
  if (source.vendor !== void 0) result.vendor = text(source.vendor);
  for (const field of numericFields) if (source[field] !== void 0) result[field] = number(source[field], field.startsWith("max"));
  for (const field of booleanFields) if (source[field] !== void 0) result[field] = boolean(source[field]);
  if (source.credits !== void 0) result.credits = typeof source.credits === "number" ? number(source.credits) : text(source.credits, 64);
  if (source.reasoning !== void 0) {
    const sourceReasoning = nested(source.reasoning), reasoning = {};
    for (const field of ["effort", "defaultEffort"]) if (sourceReasoning[field] !== void 0) {
      const effort = text(sourceReasoning[field]);
      if (!efforts.includes(effort)) throw new Error(failure);
      reasoning[field] = effort;
    }
    if (sourceReasoning.summary !== void 0) reasoning.summary = text(sourceReasoning.summary, 64);
    if (sourceReasoning.canDisableThinking !== void 0) reasoning.canDisableThinking = boolean(sourceReasoning.canDisableThinking);
    if (sourceReasoning.supportedEfforts !== void 0) {
      const values = sourceReasoning.supportedEfforts;
      if (!Array.isArray(values) || values.length > efforts.length || values.some((value2) => !efforts.includes(value2))) throw new Error(failure);
      reasoning.supportedEfforts = [...values];
    }
    result.reasoning = reasoning;
  }
  if (source.contextWindow !== void 0) {
    const sourceWindow = nested(source.contextWindow), window = {};
    if (sourceWindow.defaultLength !== void 0) window.defaultLength = number(sourceWindow.defaultLength, true);
    if (sourceWindow.supportedLengths !== void 0) {
      const values = sourceWindow.supportedLengths;
      if (!Array.isArray(values) || values.length > 16) throw new Error(failure);
      window.supportedLengths = values.map((value2) => number(value2, true));
    }
    result.contextWindow = window;
  }
  if (source.relatedModels !== void 0) {
    const sourceRelated = nested(source.relatedModels), related = {};
    for (const variant of variants) if (sourceRelated[variant] !== void 0) related[variant] = modelId(sourceRelated[variant]);
    result.relatedModels = related;
  }
  return result;
}
async function loadWorkbuddyModelConfig(broker, product, signal) {
  try {
    const response = await broker.requestFetch({
      method: "GET",
      path: "/console/enterprises/personal/models",
      headers: { Accept: "application/json" }
    }, signal);
    if (response.status !== 200 || typeof response.body_b64 !== "string" || response.body_b64.length > 1048576) throw new Error(failure);
    const bytes = Buffer.from(response.body_b64, "base64");
    if (bytes.length > 655360) throw new Error(failure);
    const root = object(JSON.parse(bytes.toString("utf8"))), data = object(root.data);
    if (root.code !== 0 || !Array.isArray(data.models) || data.models.length > 512 || !Array.isArray(data.agents)) throw new Error(failure);
    const accountCli = data.agents.map(object).find((agent) => agent.name === "cli");
    if (!accountCli || !Array.isArray(accountCli.models) || !accountCli.models.length || accountCli.models.length > 256) throw new Error(failure);
    const listedIds = accountCli.models.map(modelId), accountModels = /* @__PURE__ */ new Map();
    for (const value of data.models) {
      const source = object(value), id = modelId(source.id);
      if (accountModels.has(id)) throw new Error(failure);
      accountModels.set(id, source);
    }
    if (listedIds.some((id) => !accountModels.has(id))) throw new Error(failure);
    const ids = listedIds.filter((id) => accountModels.get(id)?.disabled !== true);
    if (!ids.length) throw new Error(failure);
    if (!Array.isArray(product.models) || !Array.isArray(product.agents)) throw new Error(failure);
    const models = new Map(JSON.parse(JSON.stringify(product.models)).map((value) => {
      const model = object(value);
      return [modelId(model.id), model];
    }));
    const agents = JSON.parse(JSON.stringify(product.agents)).map(object);
    const installedCli = agents.find((agent) => agent.name === "cli");
    if (!installedCli) throw new Error(failure);
    for (const [id, source] of accountModels) if (source.disabled !== true) models.set(id, { ...models.get(id), ...definition(source) });
    installedCli.models = ids;
    return { models: [...models.values()], agents };
  } catch {
    throw new Error(failure);
  }
}
export {
  loadWorkbuddyModelConfig
};
