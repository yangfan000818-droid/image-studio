import assert from "node:assert/strict";
import { fileURLToPath, pathToFileURL } from "node:url";
import { mkdir, mkdtemp, rmdir, symlink, unlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { before, test } from "node:test";

// Load the project's TypeScript the same way as Pi, without user settings or a model.
const pkg = process.env.PI_PACKAGE;
if (!pkg) throw new Error('Set PI_PACKAGE="$(npm root -g)/@earendil-works/pi-coding-agent"');
const cwd = fileURLToPath(new URL("..", import.meta.url));
const image = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+elaUAAAAASUVORK5CYII=";
const source = "data:image/png;base64," + image;
const prompt = "蓝色剪纸帆船，两张三角帆，暖白背景。";
const visionId = "20261224-123456-00000001";
const renderId = "20261224-123456-00000002";
const fromPi = name => import(pathToFileURL(join(pkg, "dist", name)).href);
const extension = join(cwd, ".pi/extensions/z-image.ts");
const visionJob = { id: visionId, state: "done", mode: "vision", vision: { answer: prompt } };
const renderJob = { id: renderId, state: "done", mode: "controlnet", control: "canny", control_strength: 0.85, width: 512, height: 512 };
const ready = { capabilities: { vision: true, controlnet_canny: true } };
let tools;
let runner;
let message;
let validateToolArguments;

before(async () => {
	const [
		{ loadExtensions },
		{ ExtensionRunner, SessionManager, wrapRegisteredTool },
		{ validateToolArguments: validate },
	] = await Promise.all([
		fromPi("core/extensions/loader.js"), fromPi("index.js"),
		import(pathToFileURL(join(pkg, "node_modules/@earendil-works/pi-ai/dist/index.js")).href),
	]);
	validateToolArguments = validate;
	const loaded = await loadExtensions([extension], cwd);
	assert.deepEqual(loaded.errors, []);
	const history = SessionManager.inMemory(cwd);
	message = { role: "user", timestamp: Date.now(), content: [
		{ type: "text", text: "用 Canny 锁轮廓并改为蓝色剪纸" },
		{ type: "image", mimeType: "image/png", data: image },
	] };
	history.appendMessage(message);
	runner = new ExtensionRunner(loaded.extensions, loaded.runtime, cwd, history, undefined);
	runner.getModel = () => ({ id: "omlx/Qwen4-test" });
	tools = new Map(runner.getAllRegisteredTools().map(registered => {
		const tool = wrapRegisteredTool(registered, runner);
		return [tool.name, tool];
	}));
});

function studio(t, replies) {
	const calls = [];
	t.mock.method(globalThis, "fetch", async (url, init = {}) => {
		assert.equal(new URL(url).origin, "http://127.0.0.1:7860");
		assert.equal(init.redirect, "error");
		const { pathname, search } = new URL(url);
		const endpoint = pathname + search;
		const body = init.body && JSON.parse(init.body);
		calls.push({ endpoint, method: init.method ?? "GET", body });
		assert.ok(Object.hasOwn(replies, endpoint), `Unexpected request: ${endpoint}`);
		const reply = replies[endpoint];
		if (typeof reply === "function") return reply();
		return reply instanceof Response ? reply : Response.json(reply);
	});
	return calls;
}

function imageReply(id = renderId) {
	return {
		[`/images/${id}/image.png`]: () => new Response(Buffer.from(image, "base64"), {
			headers: { "content-type": "image/png" },
		}),
	};
}

function pngReply(id = renderId, contentLength = 14 * 1024 * 1024) {
	return {
		[`/images/${id}/image.png`]: () => new Response(Buffer.from(image, "base64"), {
			headers: { "content-type": "image/png", "content-length": String(contentLength) },
		}),
	};
}

function canny(params, signal, onUpdate) {
	return tools.get("z_image_canny").execute("canny-test", params, signal, onUpdate);
}

test("the Qwen4 context points to the image skill without sending the original image to the chat model", async () => {
	const [visible] = await runner.emitContext([message]);
	assert.equal(visible.content[1].type, "text");
	assert.match(visible.content[1].text, /attachment=1.*z_image_vision.*z-image 技能选择模式/);
	assert.deepEqual(message.content[1], { type: "image", mimeType: "image/png", data: image });
});

test("Pi uses the same original attachment in the two ordered jobs and returns PNG", async t => {
	const calls = studio(t, {
		"/api/status": ready, "/api/vision": visionJob, [`/api/jobs/${visionId}`]: visionJob,
		"/api/generate": renderJob, [`/api/jobs/${renderId}`]: renderJob, ...imageReply(),
	});
	const progress = [];
	const result = await canny({ attachment: 1, instruction: "改成蓝色剪纸", width: 512, height: 512, seed: 42 },
		undefined, item => progress.push(item.content[0].text));
	assert.deepEqual(calls.slice(0, 5).map(call => call.endpoint), [
		"/api/status", "/api/vision", `/api/jobs/${visionId}`, "/api/generate", `/api/jobs/${renderId}`,
	]);
	const { body: vision } = calls[1];
	const { body: generate } = calls[3];
	assert.equal(vision.image_data, source);
	assert.match(vision.question, /改成蓝色剪纸/);
	assert.notEqual(vision.client_id, generate.client_id);
	assert.equal(generate.image_data, vision.image_data);
	assert.deepEqual(generate, {
		prompt, image_data: source, model: "z-image-turbo", control: "canny", width: 512, height: 512, seed: 42,
		review_prompt: "改成蓝色剪纸", client_id: generate.client_id,
	});
	assert.match(progress[0], /^1\/2 Qwen3-VL 反推/);
	assert.match(progress[1], /^2\/2 Canny 生图/);
	assert.equal(result.details.id, renderId);
	assert.match(result.content[0].text, /蓝色剪纸帆船/);
	assert.deepEqual(result.content.at(-1), { type: "image", data: image, mimeType: "image/png" });
});

test("status requests ten summaries, with full history only by ID and hidden details only by opt-in", async t => {
	const visible = {
		...renderJob, lora: "lumia-2-5d", lora_scale: 0.5, lora2: "auroral-nostalgia", lora2_scale: 0.5,
		prompt: "帆船".repeat(200), review_prompt: "详细要求", vision: { verdict: "pass", evidence: "详细报告" },
	};
	const hidden = { ...visible, id: visionId, group: "剪纸候选", hidden: true };
	let job = hidden;
	const calls = studio(t, {
		"/api/status": () => Response.json({ job }),
		"/api/history?limit=10": [visible], "/api/history?show=1&limit=10": [hidden, visible],
		["/api/history/" + renderId]: visible, ["/api/history/" + visionId]: hidden,
	});
	const status = tools.get("z_image_status");
	const query = async params => (await status.execute("status-test", params)).details;
	const byDefault = await query({});
	assert.equal(byDefault.status.job, null);
	assert.equal(byDefault.history[0].verdict, "pass");
	assert.equal(byDefault.history[0].lora, "lumia-2-5d");
	assert.equal(byDefault.history[0].lora2, "auroral-nostalgia");
	assert.equal(byDefault.history[0].lora2_scale, 0.5);
	assert.ok(byDefault.history[0].prompt.length < 100);
	assert.doesNotMatch(JSON.stringify(byDefault), /详细|剪纸候选/);
	job = { ...hidden, state: "generating", progress_step: 2 };
	const active = await query({});
	assert.equal(active.status.job.id, visionId);
	assert.equal(active.status.job.progress_step, 2);
	assert.equal(active.status.job.prompt, undefined);
	assert.equal((await query({ show_hidden: true })).history[0].group, "剪纸候选");
	assert.deepEqual((await query({ image_id: renderId })).history, [visible]);
	assert.deepEqual((await query({ image_id: visionId })).history, []);
	assert.deepEqual((await query({ image_id: visionId, show_hidden: true })).history, [hidden]);
	assert.equal(calls.length, 12);
});

test("a failed or cancelled retry returns the saved first picture with its original verdict", async t => {
	const first = { id: renderId, vision: { verdict: "fail", evidence: "只有一张帆。" } };
	const job = { ...renderJob, state: "error", attempt: 2, first, message: "渲染中断" };
	studio(t, {
		"/api/generate": job, ["/api/jobs/" + renderId]: () => Response.json(job), ...imageReply(),
	});
	const generate = tools.get("z_image_generate");
	for (const state of ["error", "cancelled"]) {
		job.state = state;
		const result = await generate.execute("fallback", { prompt, retry_prompt: "添加另一张帆" });
		assert.equal(result.details.state, state);
		assert.match(result.content[0].text, state === "error" ? /补画失败/ : /补画已取消/);
		assert.match(result.content[0].text, /渲染中断/);
		assert.match(result.content[0].text, /只有一张帆/);
		assert.ok(result.content[0].text.includes("/images/" + renderId + "/image.png"));
		assert.equal(result.content.at(-1).data, image);
	}
});

test("Krea 2 and its LoRA reach both generation endpoints together", async t => {
	const calls = studio(t, {
		"/api/generate": renderJob, ["/api/jobs/" + renderId]: renderJob, ...imageReply(),
	});
	for (const name of ["z_image_generate", "z_image_edit"]) {
		const params = { prompt, model: "krea-2", lora: "auroral-nostalgia", vision: false };
		if (name === "z_image_edit") params.attachment = 1;
		const tool = tools.get(name);
		const input = validateToolArguments(tool, { type: "toolCall", id: "krea", name, arguments: params });
		await tool.execute("krea", input);
	}
	const renders = calls.filter(call => call.endpoint === "/api/generate");
	assert.equal(renders.length, 2);
	for (const { body } of renders) {
		assert.equal(body.model, "krea-2");
		assert.equal(body.lora, "auroral-nostalgia");
		assert.ok(!("lora2" in body));
	}
});

test("dual Krea LoRAs reach generation endpoints and keep omitted scales for server defaults", async t => {
	const job = {
		id: renderId, state: "done", model: "krea-2", width: 512, height: 512,
		lora: "lumia-2-5d", lora_scale: 0.5, lora2: "auroral-nostalgia", lora2_scale: 0.5,
	};
	const calls = studio(t, {
		"/api/generate": () => Response.json(job), ["/api/jobs/" + renderId]: () => Response.json(job), ...imageReply(),
	});
	for (const name of ["z_image_generate", "z_image_edit"]) {
		const params = { prompt, lora: " lumia-2-5d ", lora2: " auroral-nostalgia ", vision: false };
		if (name === "z_image_edit") params.attachment = 1;
		const tool = tools.get(name);
		const input = validateToolArguments(tool, { type: "toolCall", id: "dual", name, arguments: params });
		const result = await tool.execute("dual", input);
		assert.match(result.content[0].text, /LoRA lumia-2-5d 强度 0\.5 \+ auroral-nostalgia 强度 0\.5/);
	}
	job.lora_scale = 1.2;
	job.lora2_scale = 0.3;
	const explicit = await tools.get("z_image_generate").execute("dual-scale", {
		prompt, model: "krea-2", lora: "lumia-2-5d", lora_scale: 1.2, lora2: "auroral-nostalgia", lora2_scale: 0.3, vision: false,
	});
	assert.match(explicit.content[0].text, /LoRA lumia-2-5d 强度 1\.2 \+ auroral-nostalgia 强度 0\.3/);
	const renders = calls.filter(call => call.endpoint === "/api/generate");
	assert.equal(renders.length, 3);
	for (const { body } of renders.slice(0, 2)) {
		assert.equal(body.model, undefined);
		assert.equal(body.lora, "lumia-2-5d");
		assert.equal(body.lora2, "auroral-nostalgia");
		assert.ok(!("lora_scale" in body));
		assert.ok(!("lora2_scale" in body));
	}
	assert.deepEqual(
		[renders[2].body.model, renders[2].body.lora, renders[2].body.lora_scale, renders[2].body.lora2, renders[2].body.lora2_scale],
		["krea-2", "lumia-2-5d", 1.2, "auroral-nostalgia", 0.3],
	);
});

test("a default Pi request leaves styles to the server and displays the resolved pair", async t => {
	const job = {
		id: renderId, state: "done", model: "krea-2", width: 512, height: 512,
		lora: "lumia-2-5d", lora_scale: 0.5, lora2: "auroral-nostalgia", lora2_scale: 0.5,
	};
	const calls = studio(t, {
		"/api/generate": () => Response.json(job), ["/api/jobs/" + renderId]: () => Response.json(job), ...imageReply(),
	});
	const result = await tools.get("z_image_generate").execute("default-pair", { prompt, vision: false });
	assert.equal(calls[0].endpoint, "/api/generate");
	for (const key of ["model", "lora", "lora_scale", "lora2", "lora2_scale"]) {
		assert.ok(!(key in calls[0].body), `default request should omit ${key}`);
	}
	assert.match(result.content[0].text, /LoRA lumia-2-5d 强度 0\.5 \+ auroral-nostalgia 强度 0\.5/);

	delete job.lora2;
	delete job.lora2_scale;
	job.lora_scale = 1;
	const solo = await tools.get("z_image_generate").execute("default-solo", { prompt, vision: false });
	assert.match(solo.content[0].text, /LoRA lumia-2-5d 强度 1，查看/);
	assert.doesNotMatch(solo.content[0].text, /auroral-nostalgia/);
});

test("Pi rejects invalid dual LoRA combinations before any request and enforces schema bounds", async t => {
	const calls = studio(t, {});
	const generate = tools.get("z_image_generate");
	const invalid = [
		[{ prompt, lora2: "auroral-nostalgia", vision: false }, /lora2 需要同时提供 lora/],
		[{ prompt, lora_scale: 0.5, vision: false }, /lora_scale 需要同时提供 lora/],
		[{ prompt, lora: "lumia-2-5d", lora2_scale: 0.5, vision: false }, /lora2_scale 需要同时提供 lora2/],
		[{ prompt, lora: "lumia-2-5d", lora2: " \t ", vision: false }, /lora2 不能为空/],
		[{ prompt, lora: "lumia-2-5d", lora2: " lumia-2-5d ", vision: false }, /不能使用同一个风格/],
		[{ prompt, model: "z-image-turbo", lora: "lumia-2-5d", lora2: "auroral-nostalgia", vision: false }, /仅支持 Krea 2/],
	];
	for (const [params, pattern] of invalid) await assert.rejects(generate.execute("bad-dual", params), pattern);
	assert.deepEqual(calls, []);

	const call = args => ({ type: "toolCall", id: "dual-schema", name: "z_image_generate", arguments: { prompt, ...args } });
	assert.doesNotThrow(() => validateToolArguments(generate, call({
		lora: "lumia-2-5d", lora_scale: 1.5, lora2: "auroral-nostalgia", lora2_scale: 1.5,
	})));
	for (const value of [0, -0.1, 1.51]) {
		assert.throws(() => validateToolArguments(generate, call({
			lora: "lumia-2-5d", lora2: "auroral-nostalgia", lora2_scale: value,
		})), `lora2_scale=${value}`);
	}
	for (const name of ["z_image_generate", "z_image_edit"]) {
		assert.ok(Object.hasOwn(tools.get(name).parameters.properties, "lora2"), name);
		assert.ok(Object.hasOwn(tools.get(name).parameters.properties, "lora2_scale"), name);
	}
	assert.ok(!Object.hasOwn(tools.get("z_image_canny").parameters.properties, "lora2"));
});

test("token overflow reaches Pi before any polling or cancellation", async t => {
	const calls = studio(t, { "/api/generate": () => Response.json({ detail: "提示词 513 Token，超过 512 上限" }, { status: 422 }) });
	await assert.rejects(tools.get("z_image_generate").execute("budget", { prompt }), /513 Token，超过 512/);
	assert.deepEqual(calls.map(item => item.endpoint), ["/api/generate"]);
});
test("an approved prompt skips vision and preserves explicit zero strength", async t => {
	const calls = studio(t, {
		"/api/status": { capabilities: { controlnet_canny: true, vision: false } },
		"/api/generate": renderJob, [`/api/jobs/${renderId}`]: renderJob, ...imageReply(),
	});
	await canny({ attachment: 1, prompt, control_strength: 0, steps: 12, group: "剪纸候选", hidden: true });
	assert.ok(!calls.some(call => call.endpoint === "/api/vision"));
	const body = calls[1].body;
	assert.equal(body.group, "剪纸候选");
	assert.equal(body.hidden, true);
	assert.equal(body.prompt, prompt);
	assert.equal(body.model, "z-image-turbo");
	assert.ok(!("lora" in body));
	assert.equal(body.control_strength, 0);
	assert.equal(body.steps, 12);
	assert.ok(!("review_prompt" in body));
});

test("missing ControlNet or a missing vision model does not fall back or start jobs", async t => {
	let capabilities = { controlnet_canny: false, vision: true };
	const calls = studio(t, { "/api/status": () => Response.json({ capabilities }) });
	await assert.rejects(canny({ attachment: 1, prompt }), /未启用 Canny/);
	capabilities = { controlnet_canny: true, vision: false };
	await assert.rejects(canny({ attachment: 1 }), /Qwen3-VL 不可用/);
	await assert.rejects(canny({ attachment: 1, prompt, instruction: "改色" }), /选择一个/);
	assert.deepEqual(calls.map(call => call.endpoint), ["/api/status", "/api/status"]);
});

test("an explicitly requested visual review must be available even with an approved prompt", async t => {
	const calls = studio(t, { "/api/status": { capabilities: { controlnet_canny: true, vision: false } } });
	await assert.rejects(canny({ attachment: 1, prompt, vision: true }), /无法进行要求的视觉复核/);
	assert.deepEqual(calls.map(call => call.endpoint), ["/api/status"]);
});

test("a blank review prompt is rejected before any inference", async t => {
	const calls = studio(t, {});
	await assert.rejects(canny({ attachment: 1, review_prompt: " \t " }), /review_prompt 不能为空/);
	assert.deepEqual(calls, []);
});

test("a failed or empty Qwen3-VL result never submits Canny", async t => {
	let result = { id: visionId, state: "error", message: "看图失败" };
	const calls = studio(t, {
		"/api/status": ready, "/api/vision": visionJob, [`/api/jobs/${visionId}`]: () => Response.json(result),
	});
	await assert.rejects(canny({ attachment: 1 }), /看图失败/);
	result = { ...visionJob, vision: { answer: "  " } };
	await assert.rejects(canny({ attachment: 1 }), /未开始 Canny 生图/);
	assert.ok(!calls.some(call => call.endpoint === "/api/generate"));
});

test("cancel between phases does not submit a render", async t => {
	const controller = new AbortController();
	const calls = studio(t, {
		"/api/status": ready, "/api/vision": visionJob, [`/api/jobs/${visionId}`]: visionJob,
		[`/api/cancel/${visionId}`]: { ...visionJob, state: "cancelled" },
	});
	await assert.rejects(canny({ attachment: 1 }, controller.signal, () => controller.abort()), { name: "AbortError" });
	assert.equal(calls.filter(call => call.endpoint === `/api/cancel/${visionId}`).length, 1);
	assert.ok(!calls.some(call => call.endpoint === "/api/generate"));
});

test("cancel during Canny targets the render job, not the finished vision job", async t => {
	const controller = new AbortController();
	const calls = studio(t, {
		"/api/status": ready, "/api/vision": visionJob, [`/api/jobs/${visionId}`]: visionJob,
		"/api/generate": { ...renderJob, state: "queued" },
		[`/api/jobs/${renderId}`]: { ...renderJob, state: "generating" },
		[`/api/cancel/${renderId}`]: { ...renderJob, state: "cancelled" },
	});
	await assert.rejects(canny({ attachment: 1 }, controller.signal, update => {
		if (update.details.id === renderId) controller.abort();
	}), { name: "AbortError" });
	assert.deepEqual(calls.filter(call => call.endpoint.startsWith("/api/cancel/")).map(call => call.endpoint), [`/api/cancel/${renderId}`]);
});

test("ordinary Pi image-to-image still uses image_strength and not ControlNet", async t => {
	const ordinary = { id: renderId, state: "done", mode: "image-to-image", width: 768, height: 1024 };
	const calls = studio(t, { "/api/generate": ordinary, [`/api/jobs/${renderId}`]: ordinary, ...imageReply() });
	const result = await tools.get("z_image_edit").execute("edit-test", { attachment: 1, prompt });
	assert.equal(calls[0].body.image_data, source);
	assert.equal(calls[0].body.image_strength, 0.75);
	assert.ok(!("control" in calls[0].body));
	assert.equal(result.content.at(-1).type, "image");
	assert.deepEqual(calls.map(call => call.endpoint), ["/api/generate", `/api/jobs/${renderId}`, `/images/${renderId}/image.png`]);
});

test("Pi has no color audit parameters or color-only retry", async t => {
	for (const name of ["z_image_generate", "z_image_edit", "z_image_canny", "z_image_review"]) {
		assert.ok(!Object.hasOwn(tools.get(name).parameters.properties, "check_color"));
		assert.ok(!Object.hasOwn(tools.get(name).parameters.properties, "check_box"));
	}
	const calls = studio(t, {});
	await assert.rejects(tools.get("z_image_edit").execute("retry-test", {
		attachment: 1, prompt, vision: false, retry_prompt: "一张蓝色剪纸帆船。",
	}), /补画需要开启视觉复核/);
	assert.deepEqual(calls, []);
});

test("historical review only retrieves the PNG and runs the requested visual review", async t => {
	const reviewed = { ...visionJob, vision: { verdict: "pass", evidence: "双眼被刘海遮挡。", fix: "" } };
	const calls = studio(t, { ...imageReply(), "/api/vision": reviewed, [`/api/jobs/${visionId}`]: reviewed });
	const result = await tools.get("z_image_review").execute("review-test", { image_id: renderId, review_prompt: "核对双眼是否被刘海遮挡。" });
	assert.deepEqual(calls.map(call => call.endpoint), [`/images/${renderId}/image.png`, "/api/vision", `/api/jobs/${visionId}`]);
	assert.equal(calls[1].body.review, true);
	assert.match(result.content[0].text, /双眼被刘海遮挡/);
});

async function scriptedSession(t, projectDir = cwd) {
	const [
		{ createAgentSession, DefaultResourceLoader, ModelRuntime, SessionManager, SettingsManager },
		{ fauxProvider, fauxAssistantMessage, fauxToolCall, InMemoryCredentialStore },
	] = await Promise.all([
		fromPi("index.js"),
		import(pathToFileURL(join(pkg, "node_modules/@earendil-works/pi-ai/dist/index.js")).href),
	]);
	const agentDir = await mkdtemp(join(tmpdir(), "pi-image-loop-test-"));
	t.after(() => rmdir(agentDir));
	const priorOffline = process.env.PI_OFFLINE;
	process.env.PI_OFFLINE = "1";
	t.after(() => {
		if (priorOffline === undefined) delete process.env.PI_OFFLINE;
		else process.env.PI_OFFLINE = priorOffline;
	});
	const settingsManager = SettingsManager.inMemory({
		images: { autoResize: false }, cacheWarming: "off", retry: { enabled: false }, compaction: { enabled: false },
	}, { projectTrusted: false });
	const resourceLoader = new DefaultResourceLoader({
		cwd: projectDir, agentDir, settingsManager,
		noExtensions: true, noSkills: true, noPromptTemplates: true, noThemes: true, noContextFiles: true,
		additionalExtensionPaths: [extension],
	});
	await resourceLoader.reload();
	const modelRuntime = await ModelRuntime.create({
		credentials: new InMemoryCredentialStore(), modelsPath: null, refreshOnCreate: false,
	});
	const faux = fauxProvider();
	modelRuntime.registerNativeProvider(faux.provider);
	const { session, extensionsResult } = await createAgentSession({
		cwd: projectDir, agentDir, settingsManager, resourceLoader, modelRuntime, model: faux.getModel(),
		sessionManager: SessionManager.inMemory(projectDir),
		tools: ["read", "z_image_vision", "z_image_generate", "z_image_edit", "z_image_canny", "z_image_review", "z_image_status", "z_image_cancel"],
	});
	t.after(async () => {
		session.dispose();
		await modelRuntime.dispose();
	});
	assert.deepEqual(extensionsResult.errors, []);
	await session.bindExtensions({});
	return {
		session, faux, reply: fauxAssistantMessage, call: fauxToolCall,
		ask: (text, images = 1) => session.prompt(text, { images: Array.from({ length: images }, () => ({ type: "image", mimeType: "image/png", data: image })) }),
	};
}

test("Pi blocks repeated reworded vision calls and ends the loop without a fresh Studio job", async t => {
	const calls = studio(t, { "/api/vision": visionJob, [`/api/jobs/${visionId}`]: visionJob });
	const { session, faux, ask, reply, call } = await scriptedSession(t);
	const lookup = question => call("z_image_vision", { attachment: 1, question });
	faux.setResponses([
		reply(lookup("描述这张图的轮廓。")),
		reply(call("z_image_vision", { attachment: "1", question: "这张图长什么样？" })),
		reply([call("z_image_status", {}), lookup("再看一次构图。")]),
		reply("不应请求此回复。"),
	]);
	await ask("看一下附件。");
	assert.deepEqual(calls.map(item => item.endpoint), ["/api/vision", `/api/jobs/${visionId}`]);
	assert.equal(faux.getPendingResponseCount(), 1);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.deepEqual(results.map(message => [message.toolName, message.isError]), [
		["z_image_vision", false], ["z_image_vision", true], ["z_image_status", true], ["z_image_vision", true],
	]);
	assert.match(results[0].content[0].text, /蓝色剪纸帆船/);
	assert.match(results[1].content[0].text, /未提交重复任务/);
	assert.match(results.at(-1).content[0].text, /已停止重复图片调用/);

	faux.setResponses([reply(lookup("描述这张图的轮廓。")), reply("已重新观察。")]);
	await ask("请重新看一次这个附件。");
	assert.equal(calls.filter(item => item.endpoint === "/api/vision").length, 2);
	assert.equal(faux.getPendingResponseCount(), 0);
});

test("Pi blocks repeats after a failed lookup but allows a different attachment", async t => {
	let lookups = 0;
	const second = { ...visionJob, id: "20261224-123456-00000003" };
	const calls = studio(t, {
		"/api/vision": () => Response.json(++lookups === 1 ? visionJob : second),
		[`/api/jobs/${visionId}`]: { ...visionJob, state: "error", message: "看图失败" },
		[`/api/jobs/${second.id}`]: second,
	});
	const { session, faux, ask, reply, call } = await scriptedSession(t);
	faux.setResponses([
		reply(call("z_image_vision", { attachment: 1, question: "图一是什么？" })),
		reply([call("z_image_vision", { attachment: 1, question: "重看图一。" }),
			call("z_image_vision", { attachment: 2, question: "图二是什么？" })]),
		reply("图一未核实，图二已看过。"),
	]);
	await ask("分别看看两张图。", 2);
	assert.deepEqual(calls.filter(item => item.endpoint === "/api/vision").map(item => item.body.question), ["图一是什么？", "图二是什么？"]);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.deepEqual(results.map(message => message.isError), [true, true, false]);
	assert.equal(faux.getPendingResponseCount(), 0);
});

test("Pi still allows vision, ordinary image-to-image, and a separate visual review", async t => {
	const ordinary = { ...renderJob, mode: "image-to-image", control: undefined };
	const reviewed = { ...visionJob, id: "20261224-123456-00000003", vision: { verdict: "pass", evidence: "衣服仍是粉色。", fix: "" } };
	let lookups = 0;
	const calls = studio(t, {
		"/api/vision": () => Response.json(++lookups === 1 ? visionJob : reviewed),
		[`/api/jobs/${visionId}`]: visionJob, [`/api/jobs/${reviewed.id}`]: reviewed,
		"/api/generate": ordinary, [`/api/jobs/${renderId}`]: ordinary, ...imageReply(),
	});
	const { session, faux, ask, reply, call } = await scriptedSession(t);
	faux.setResponses([
		reply(call("z_image_vision", { attachment: 1, question: "反推提示词。" })),
		reply(call("z_image_edit", { attachment: 1, prompt, vision: false })),
		reply(call("z_image_review", { image_id: renderId, review_prompt: "核对服装。" })),
		reply("已完成。"),
	]);
	await ask("先看图再改绘，最后复核成图。");
	assert.deepEqual(calls.filter(item => item.method === "POST").map(item => item.endpoint), ["/api/vision", "/api/generate", "/api/vision"]);
	assert.ok(!calls.some(item => item.endpoint.endsWith("/colors")));
	assert.deepEqual(session.messages.filter(message => message.role === "toolResult").map(message => message.isError), [false, false, false]);
	assert.equal(faux.getPendingResponseCount(), 0);
});

test("Pi reuses a completed Canny review across tools, then allows a new user request", async t => {
	const criterion = "核对两张帆和一根桅杆。";
	const rendered = { ...renderJob, review_prompt: criterion, vision: { verdict: "pass", evidence: "有两张帆和一根桅杆。", fix: "" } };
	const calls = studio(t, {
		"/api/status": ready, "/api/vision": visionJob, [`/api/jobs/${visionId}`]: visionJob,
		"/api/generate": rendered, [`/api/jobs/${renderId}`]: rendered, ...imageReply(),
	});
	const { session, faux, ask, reply, call } = await scriptedSession(t);
	faux.setResponses([
		reply(call("z_image_canny", { attachment: 1, review_prompt: criterion })),
		reply(call("z_image_vision", { image_id: renderId, question: "船帆和桅杆各有几个？" })),
		reply([call("z_image_review", { image_id: renderId }), call("z_image_review", { image_id: renderId, review_prompt: ` ${criterion} ` })]),
		reply("不应执行到这里。"),
	]);
	await ask("生成并核对新图的帆和桅杆。");
	assert.deepEqual(calls.map(item => item.endpoint), ["/api/status", "/api/vision", `/api/jobs/${visionId}`, "/api/generate", `/api/jobs/${renderId}`, `/images/${renderId}/image.png`]);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.deepEqual(results.map(message => message.isError), [false, true, true, true]);
	assert.doesNotMatch(results[1].content[0].text, /已停止/);
	assert.match(results[1].content[0].text, /未提交重复任务[\s\S]*有两张帆和一根桅杆/);
	for (const r of results.slice(2)) assert.match(r.content[0].text, /已停止重复图片调用[\s\S]*已有视觉复核报告/);
	assert.equal(faux.getPendingResponseCount(), 1);

	faux.setResponses([reply(call("z_image_vision", { image_id: renderId, question: "请重新看船帆。" })), reply("已重新查看。")]);
	await ask("重新看上轮成图。", 0);
	assert.equal(calls.filter(item => item.endpoint === "/api/vision").length, 2);
	assert.equal(calls.filter(item => item.endpoint === `/images/${renderId}/image.png`).length, 2);
	assert.equal(faux.getPendingResponseCount(), 0);
});

test("Pi associates each retry report with its own image and allows a new review criterion", async t => {
	const finalId = "20261224-123456-00000003";
	const sourceId = "20261224-123456-00000004";
	const criterion = "核对帆的数量。";
	const rendered = {
		...renderJob, mode: "image-to-image", control: undefined, image_id: sourceId, review_prompt: criterion, result_id: finalId,
		first: { id: renderId, vision: { verdict: "fail", evidence: "首图只有一张帆。", fix: "增加一张。" } },
		vision: { verdict: "uncertain", evidence: "补画图的第二张帆部分被遮挡。", fix: "" },
	};
	const reviewed = { ...visionJob, vision: { verdict: "pass", evidence: "没有文字。", fix: "" } };
	const calls = studio(t, {
		"/api/generate": rendered, [`/api/jobs/${renderId}`]: rendered,
		"/api/vision": reviewed, [`/api/jobs/${visionId}`]: reviewed,
		...imageReply(sourceId), ...imageReply(finalId),
	});
	const { session, faux, ask, reply, call } = await scriptedSession(t);
	faux.setResponses([
		reply(call("z_image_edit", { image_id: sourceId, prompt, review_prompt: criterion, retry_prompt: "两张三角帆。" })),
		reply([call("z_image_vision", { image_id: finalId, question: "复查补画图的帆。" }),
			call("z_image_review", { image_id: renderId, review_prompt: criterion }),
			call("z_image_review", { image_id: finalId, review_prompt: "核对有无文字。" })]),
		reply([call("z_image_review", { image_id: finalId, vision: false }),
			call("z_image_vision", { image_id: sourceId, question: "确认原图。" })]),
		reply("已复用旧报告，完成新项目。"),
	]);
	await ask("改绘，允许补画一次，另核对文字和原图。", 0);
	assert.deepEqual(calls.filter(item => item.method === "POST").map(item => [item.endpoint, item.body.image_id, item.body.question]), [
		["/api/generate", undefined, undefined], ["/api/vision", finalId, "核对有无文字。"], ["/api/vision", undefined, "确认原图。"],
	]);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.deepEqual(results.map(message => message.isError), [false, true, true, false, false, false]);
	assert.match(results[1].content[0].text, /补画图的第二张帆部分被遮挡/);
	assert.match(results[2].content[0].text, /首图只有一张帆/);
	assert.equal(faux.getPendingResponseCount(), 0);
});

test("an unavailable built-in report allows review, and that completed review is then reused", async t => {
	const criterion = "核对两张帆。";
	const rendered = { ...renderJob, mode: "text-to-image", hidden: true, review_prompt: criterion, vision: { verdict: "unavailable", evidence: "视觉复核未完成。" } };
	const reviewed = { ...visionJob, vision: { verdict: "pass", evidence: "两张帆。", fix: "" } };
	const calls = studio(t, {
		"/api/generate": rendered, [`/api/jobs/${renderId}`]: rendered, ...imageReply(),
		[`/api/history/${renderId}`]: rendered, "/api/vision": reviewed, [`/api/jobs/${visionId}`]: reviewed,
	});
	const { session, faux, ask, reply, call } = await scriptedSession(t);
	faux.setResponses([
		reply(call("z_image_generate", { prompt, review_prompt: criterion })),
		reply(call("z_image_review", { image_id: renderId })),
		reply(call("z_image_vision", { image_id: renderId, question: "再数一次帆。" })),
		reply("已有报告。"),
	]);
	await ask("画帆船并核对帆的数量。", 0);
	assert.deepEqual(calls.filter(item => item.method === "POST").map(item => item.endpoint), ["/api/generate", "/api/vision"]);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.deepEqual(results.map(message => message.isError), [false, false, true]);
	assert.match(results.at(-1).content[0].text, /未提交重复任务[\s\S]*两张帆/);
	assert.equal(faux.getPendingResponseCount(), 0);
});

test("Pi resolves path aliases without letting invalid siblings poison the guard", async t => {
	const projectDir = await mkdtemp(join(tmpdir(), "pi-image-project-test-"));
	const filename = join(projectDir, "source.png");
	const alias = join(projectDir, "alias.png");
	await writeFile(filename, Buffer.from(image, "base64"));
	await symlink("source.png", alias);
	t.after(async () => {
		await unlink(alias);
		await unlink(filename);
		await rmdir(projectDir);
	});
	const calls = studio(t, { "/api/vision": visionJob, [`/api/jobs/${visionId}`]: visionJob });
	const { session, faux, ask, reply, call } = await scriptedSession(t, projectDir);
	faux.setResponses([
		reply([call("z_image_vision", { image_path: "source.png", question: { trim: true } }),
			call("z_image_vision", { image_path: "source.png", question: "分析构图。" })]),
		reply(call("z_image_vision", { image_path: alias, question: "再看看这张图。" })),
		reply([call("z_image_vision", { image_path: filename, question: "再看一次。" }),
			call("read", { path: "source.png" })]),
		reply("已描述。"),
	]);
	await ask("看看项目里的图片。", 0);
	assert.deepEqual(calls.filter(item => item.method === "POST").map(item => item.body.question), ["分析构图。"]);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.deepEqual(results.map(message => message.isError), [true, false, true, true, false]);
	for (const duplicate of results.slice(2, 4)) assert.match(duplicate.content[0].text, /未提交重复任务/);
	assert.equal(results[4].toolName, "read");
	assert.equal(faux.getPendingResponseCount(), 0);
});

test("Pi merges equivalent render defaults and preserves explicit zero and different review choices", async t => {
	const calls = studio(t, {
		"/api/status": ready, "/api/generate": renderJob, ["/api/jobs/" + renderId]: renderJob,
		"/api/vision": visionJob, ["/api/jobs/" + visionId]: visionJob, ...imageReply(),
	});
	const { session, faux, ask, reply, call } = await scriptedSession(t);
	const defaults = { width: 768, height: 1024 };
	const style = {
		model: "krea-2", lora: "lumia-2-5d", lora_scale: 0.5,
		lora2: "auroral-nostalgia", lora2_scale: 0.5, steps: 10,
	};
	const edit = fields => call("z_image_edit", { prompt, attachment: 1, ...fields });
	const canny = fields => call("z_image_canny", { instruction: "画帆船", attachment: 1, ...fields });
	faux.setResponses([
		reply([edit({}), edit({ ...defaults, ...style, image_strength: 0.75, vision: true, review_prompt: prompt }),
			edit({ image_strength: 0 }), edit({ vision: false }), edit({ vision: false, review_prompt: "忽略" })]),
		reply([canny({}), canny({ ...defaults, steps: 20, control_strength: 0.85, review_prompt: "画帆船" })]),
		reply("已比较。"),
	]);
	await ask("比较几版帆船。", 1);
	assert.deepEqual(calls.filter(item => item.endpoint === "/api/generate").map(({ body }) => body.image_strength),
		[0.75, 0, 0.75, undefined]);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.deepEqual(results.map(message => message.isError), [false, true, false, false, true, false, true]);
});

test("Pi distinguishes the default Krea style from original models and Z-Image styles", async t => {
	const calls = studio(t, { "/api/generate": renderJob, [`/api/jobs/${renderId}`]: renderJob, ...imageReply() });
	const { session, faux, ask, reply, call } = await scriptedSession(t);
	const render = fields => call("z_image_generate", { prompt, vision: false, ...fields });
	faux.setResponses([
		reply([render({}),
			render({ model: "krea-2", lora: "lumia-2-5d", lora_scale: 0.5, lora2: "auroral-nostalgia", lora2_scale: 0.5, steps: 10 }),
			render({ lora: "lumia-2-5d", lora2: "auroral-nostalgia" }),
			render({ model: "krea-2", lora: "lumia-2-5d", steps: 10 }),
			render({ model: "krea-2", lora: "auroral-nostalgia", steps: 10 }),
			render({ model: "krea-2" }), render({ lora: "auroral-nostalgia", lora_scale: 0.7 }),
			render({ model: "z-image-turbo" }), render({ lora: "detail" }),
			render({ model: "z-image-turbo", lora: "detail", steps: 9 })]),
		reply("已比较。"),
	]);
	await ask("对比底模和风格。", 0);
	const renders = calls.filter(item => item.endpoint === "/api/generate");
	assert.deepEqual(renders.map(({ body }) => [body.model, body.lora, body.lora_scale, body.lora2, body.lora2_scale]), [
		[undefined, undefined, undefined, undefined, undefined],
		["krea-2", "lumia-2-5d", undefined, undefined, undefined],
		["krea-2", "auroral-nostalgia", undefined, undefined, undefined],
		["krea-2", undefined, undefined, undefined, undefined],
		[undefined, "auroral-nostalgia", 0.7, undefined, undefined],
		["z-image-turbo", undefined, undefined, undefined, undefined],
		[undefined, "detail", undefined, undefined, undefined],
	]);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.deepEqual(results.map(message => message.isError),
		[false, true, true, false, false, false, false, false, false, true]);
});

test("blocked duplicates do not spend the allowance for distinct render variants", async t => {
	const calls = studio(t, { "/api/generate": renderJob, [`/api/jobs/${renderId}`]: renderJob, ...imageReply() });
	const { session, faux, ask, reply, call } = await scriptedSession(t);
	const render = seed => call("z_image_generate", { prompt, seed, vision: false, group: "帆船", hidden: seed === 0 });
	faux.setResponses([
		reply([render(0), ...Array.from({ length: 9 }, () => call("z_image_generate", {
			vision: false, seed: "0", prompt: ` ${prompt} `, group: "另一个组", hidden: false,
		}))]),
		reply(render(1)),
		reply("已生成两版。"),
	]);
	await ask("用两个种子画两版。", 0);
	assert.deepEqual(calls.filter(item => item.method === "POST").map(({ body }) => [body.seed, body.group, body.hidden]),
		[[0, "帆船", true], [1, "帆船", false]]);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.equal(results.length, 11);
	for (const duplicate of results.slice(1, -1)) assert.match(duplicate.content[0].text, /未提交重复任务/);
	assert.equal(results.at(-1).isError, false);
	assert.equal(faux.getPendingResponseCount(), 0);
});

test("Pi allows a different review requirement but blocks repeating the same one", async t => {
	const reviewed = { ...visionJob, vision: { verdict: "pass", evidence: "已核对。", fix: "" } };
	const calls = studio(t, { ...imageReply(), "/api/vision": reviewed, [`/api/jobs/${visionId}`]: reviewed });
	const { session, faux, ask, reply, call } = await scriptedSession(t);
	const review = review_prompt => call("z_image_review", { image_id: renderId, review_prompt });
	faux.setResponses([
		reply(review("核对姿势。")),
		reply([review(" 核对姿势。 "), review("核对遮挡。")]),
		reply("已复核。"),
	]);
	await ask("分别核对姿势和遮挡。", 0);
	assert.deepEqual(calls.filter(item => item.method === "POST").map(item => item.body.question), ["核对姿势。", "核对遮挡。"]);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.deepEqual(results.map(message => message.isError), [false, true, false]);
	assert.match(results[1].content[0].text, /未提交重复任务/);
	assert.equal(faux.getPendingResponseCount(), 0);
});

test("Pi caps distinct operations for one user message but still allows cancellation", async t => {
	const cancel = `/api/cancel/${renderId}`;
	const calls = studio(t, {
		"/api/generate": renderJob, [`/api/jobs/${renderId}`]: renderJob, ...imageReply(),
		[cancel]: { ...renderJob, state: "cancelled" },
	});
	const { session, faux, ask, reply, call } = await scriptedSession(t);
	const render = seed => call("z_image_generate", { prompt, seed, vision: false });
	faux.setResponses([
		reply(Array.from({ length: 9 }, (_, seed) => render(seed))),
		reply([render(9), call("z_image_cancel", { id: renderId })]),
		reply(render(10)),
		reply("不应请求此回复。"),
	]);
	await ask("生成多版后停止。", 0);
	assert.deepEqual(calls.filter(item => item.endpoint === "/api/generate").map(item => item.body.seed), [0, 1, 2, 3, 4, 5, 6, 7]);
	assert.equal(calls.at(-1).endpoint, cancel);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.match(results[8].content[0].text, /8 项不同图片任务的上限/);
	assert.equal(results.find(message => message.toolName === "z_image_cancel").isError, false);
	assert.match(results.at(-1).content[0].text, /已停止重复图片调用.*8 项不同图片任务的上限/);
	assert.equal(faux.getPendingResponseCount(), 1);
});

test("a missing job fails immediately without retry, cancel, or a misleading status error", async t => {
	const calls = studio(t, {
		"/api/generate": { ...renderJob, state: "queued" },
		[`/api/jobs/${renderId}`]: () => Response.json({ detail: "找不到该任务" }, { status: 404 }),
	});
	await assert.rejects(tools.get("z_image_generate").execute("missing-job", { prompt, vision: false }), /找不到生成任务/);
	assert.deepEqual(calls.map(call => call.endpoint), ["/api/generate", `/api/jobs/${renderId}`]);
});

test("FastAPI validation errors list up to three field names and messages", async t => {
	const calls = studio(t, {
		"/api/generate": () => Response.json({ detail: [
			{ loc: ["body", "control_strength"], msg: "Extra inputs are not permitted", type: "extra_forbidden" },
			{ loc: ["body", "prompt"], msg: "Field required", type: "missing" },
			{ loc: ["body", "seed"], msg: "Input should be a valid integer", type: "int_parsing" },
			{ loc: ["body", "width"], msg: "Fourth error is omitted", type: "ignored" },
		] }, { status: 422 }),
	});
	await assert.rejects(tools.get("z_image_edit").execute("validation-test", { attachment: 1, prompt }), error => {
		assert.match(error.message, /^参数校验失败：/);
		assert.match(error.message, /control_strength Extra inputs are not permitted/);
		assert.match(error.message, /prompt Field required/);
		assert.match(error.message, /seed Input should be a valid integer/);
		assert.doesNotMatch(error.message, /Fourth error is omitted/);
		assert.doesNotMatch(error.message, /Image Studio 服务返回 422/);
		return true;
	});
	assert.deepEqual(calls.map(call => call.endpoint), ["/api/generate"]);
});

test("a network failure points to the local service without cancelling a new job", async t => {
	const calls = studio(t, { "/api/generate": () => { throw new TypeError("fetch failed"); } });
	await assert.rejects(tools.get("z_image_generate").execute("network-test", { prompt, vision: false }), error => {
		assert.match(error.message, /7860/);
		assert.match(error.message, /\.\/start\.command/);
		return true;
	});
	assert.deepEqual(calls.map(call => call.endpoint), ["/api/generate"]);
});

test("a submit timeout cancels the client and reports the timeout", async t => {
	const calls = [];
	t.mock.method(globalThis, "fetch", async (url, init = {}) => {
		const endpoint = new URL(url).pathname;
		calls.push({ endpoint, body: init.body && JSON.parse(init.body) });
		if (endpoint === "/api/generate") throw new DOMException("The operation was aborted due to timeout", "TimeoutError");
		return Response.json({ state: "cancelled" });
	});
	await assert.rejects(tools.get("z_image_edit").execute("submit-timeout", { attachment: 1, prompt }),
		/提交任务超时，已请求取消，请在 7860 查看状态/);
	assert.deepEqual(calls.map(call => call.endpoint), ["/api/generate", `/api/cancel-by-client/${calls[0].body.client_id}`]);
});

test("poll timeouts retry three times, cancel the job, and never masquerade as an invalid response", async t => {
	const calls = studio(t, {
		"/api/generate": { ...renderJob, state: "queued" },
		[`/api/jobs/${renderId}`]: () => Promise.reject(new DOMException("The operation was aborted due to timeout", "TimeoutError")),
		[`/api/cancel/${renderId}`]: { ...renderJob, state: "cancelled" },
	});
	await assert.rejects(tools.get("z_image_generate").execute("poll-timeout", { prompt, vision: false }), error => {
		assert.match(error.message, /暂时无法跟踪/);
		assert.doesNotMatch(error.message, /响应无效/);
		return true;
	});
	assert.deepEqual(calls.map(call => call.endpoint), [
		"/api/generate", `/api/jobs/${renderId}`, `/api/jobs/${renderId}`, `/api/jobs/${renderId}`, `/api/cancel/${renderId}`,
	]);
});

test("a persistent 500 during polling retries three times and reports the last HTTP error", async t => {
	const calls = studio(t, {
		"/api/generate": { ...renderJob, state: "queued" },
		[`/api/jobs/${renderId}`]: () => Response.json({ detail: "内部渲染失败" }, { status: 500 }),
		[`/api/cancel/${renderId}`]: { ...renderJob, state: "cancelled" },
	});
	await assert.rejects(tools.get("z_image_generate").execute("poll-500", { prompt, vision: false }), error => {
		assert.match(error.message, /暂时无法跟踪/);
		assert.match(error.message, /HTTP 500/);
		assert.match(error.message, /内部渲染失败/);
		return true;
	});
	assert.deepEqual(calls.map(call => call.endpoint), [
		"/api/generate", `/api/jobs/${renderId}`, `/api/jobs/${renderId}`, `/api/jobs/${renderId}`, `/api/cancel/${renderId}`,
	]);
});

test("a 2K preview above 12 MiB still loads for a finished generation", async t => {
	const calls = studio(t, {
		"/api/generate": renderJob, [`/api/jobs/${renderId}`]: renderJob, ...pngReply(renderId, 14 * 1024 * 1024),
	});
	const result = await tools.get("z_image_generate").execute("large-preview", { prompt, vision: false });
	assert.deepEqual(calls.map(call => call.endpoint), ["/api/generate", `/api/jobs/${renderId}`, `/images/${renderId}/image.png`]);
	assert.deepEqual(result.content.at(-1), { type: "image", data: image, mimeType: "image/png" });
	assert.doesNotMatch(result.content[0].text, /预览未能载入/);
});

test("image_id sources still reject images above 12 MiB", async t => {
	const calls = studio(t, { ...pngReply(renderId, 14 * 1024 * 1024) });
	await assert.rejects(tools.get("z_image_edit").execute("large-source", { image_id: renderId, prompt }), /12 MiB/);
	assert.deepEqual(calls.map(call => call.endpoint), [`/images/${renderId}/image.png`]);
});

test("a preview above 24 MiB degrades gracefully and keeps the finished results", async t => {
	const finished = {
		...renderJob, result_id: renderId, vision: { verdict: "pass", evidence: "有两张帆。", fix: "" },
	};
	const calls = studio(t, {
		"/api/generate": finished, [`/api/jobs/${renderId}`]: finished, ...pngReply(renderId, 25 * 1024 * 1024),
	});
	const result = await tools.get("z_image_generate").execute("too-large-preview", { prompt, vision: false });
	assert.deepEqual(calls.map(call => call.endpoint), ["/api/generate", `/api/jobs/${renderId}`, `/images/${renderId}/image.png`]);
	assert.equal(result.content.some(part => part.type === "image"), false);
	assert.match(result.content[0].text, new RegExp(`已生成 ${renderId}.*http://127\\.0\\.0\\.1:7860/images/${renderId}/image\\.png`));
	assert.match(result.content[0].text, /成图预览未能载入，请通过上方链接查看原图/);
	assert.match(result.content[0].text, /视觉复核 · 符合：有两张帆。/);
	assert.deepEqual(result.details, finished);
});

test("a failed review preview still runs the vision check unless vision is disabled", async t => {
	const reviewed = { ...visionJob, vision: { verdict: "pass", evidence: "核对完成。", fix: "" } };
	const broken = () => Response.json({ detail: "预览失败" }, { status: 500 });
	const calls = studio(t, {
		[`/images/${renderId}/image.png`]: broken,
		"/api/vision": reviewed, [`/api/jobs/${visionId}`]: reviewed,
	});
	const result = await tools.get("z_image_review").execute("review-no-preview", { image_id: renderId, review_prompt: "  核对。  " });
	assert.deepEqual(calls.map(call => call.endpoint), [`/images/${renderId}/image.png`, "/api/vision", `/api/jobs/${visionId}`]);
	assert.equal(calls[1].body.question, "核对。");
	assert.equal(result.content.some(part => part.type === "image"), false);
	assert.match(result.content[0].text, new RegExp(`成图预览未能载入，请查看 http://127\\.0\\.0\\.1:7860/images/${renderId}/image\\.png`));
	assert.equal(result.details.image_id, renderId);
	assert.equal(result.details.review_prompt, "核对。");
	assert.deepEqual(result.details.vision, reviewed.vision);

	await assert.rejects(tools.get("z_image_review").execute("review-no-vision", { image_id: renderId, vision: false }), /生成图片读取失败/);
});

test("generation submits the trimmed review prompt", async t => {
	const calls = studio(t, {
		"/api/generate": renderJob, [`/api/jobs/${renderId}`]: renderJob, ...imageReply(),
	});
	await tools.get("z_image_generate").execute("trimmed-review", { prompt, review_prompt: "  核对帆船。  " });
	assert.equal(calls[0].body.review_prompt, "核对帆船。");
});

test("blank review prompts are rejected before fetching the image", async t => {
	const calls = studio(t, {});
	await assert.rejects(tools.get("z_image_review").execute("blank-review", { image_id: renderId, review_prompt: " \t " }),
		/review_prompt 不能为空/);
	assert.deepEqual(calls, []);
});

test("tool schemas reject unknown parameters and generate omits image-only fields", () => {
	const generate = tools.get("z_image_generate").parameters;
	const edit = tools.get("z_image_edit").parameters;
	for (const key of ["image_path", "image_id", "attachment", "image_strength"]) {
		assert.ok(!Object.hasOwn(generate.properties, key), `generate should omit ${key}`);
		assert.ok(Object.hasOwn(edit.properties, key), `edit should include ${key}`);
	}
	for (const name of ["z_image_generate", "z_image_edit", "z_image_canny", "z_image_vision", "z_image_review", "z_image_status", "z_image_cancel"]) {
		assert.equal(tools.get(name).parameters.additionalProperties, false, name);
	}
	for (const name of ["z_image_generate", "z_image_edit", "z_image_canny"]) {
		assert.equal(tools.get(name).parameters.properties.group.pattern, "^[^\\x00-\\x1f\\x7f]+$", name);
	}
	const call = (name, args) => ({ type: "toolCall", id: "schema-test", name, arguments: args });
	assert.throws(() => validateToolArguments(tools.get("z_image_generate"), call("z_image_generate", { prompt, control_strength: 0.5 })));
	assert.throws(() => validateToolArguments(tools.get("z_image_generate"), call("z_image_generate", { prompt, image_path: "source.png" })));
	assert.throws(() => validateToolArguments(tools.get("z_image_edit"), call("z_image_edit", { prompt, control_strength: 0.5 })));
	assert.doesNotThrow(() => validateToolArguments(tools.get("z_image_generate"), call("z_image_generate", { prompt })));
	assert.doesNotThrow(() => validateToolArguments(tools.get("z_image_edit"), call("z_image_edit", { prompt, attachment: 1 })));
});

test("generation prechecks prompt, review prompt, group, and explicit vision availability before inference", async t => {
	const calls = studio(t, { "/api/status": { capabilities: { vision: false } } });
	await assert.rejects(tools.get("z_image_generate").execute("blank-prompt", { prompt: " \t ", vision: false }), /prompt 不能为空/);
	await assert.rejects(tools.get("z_image_generate").execute("blank-review", { prompt, review_prompt: "  " }), /review_prompt 不能为空/);
	await assert.rejects(tools.get("z_image_generate").execute("bad-group", { prompt, vision: false, group: "a\ngroup" }),
		/group 不能包含控制字符/);
	assert.deepEqual(calls, []);
	await assert.rejects(tools.get("z_image_generate").execute("no-vision", { prompt, vision: true }), /视觉复核/);
	assert.deepEqual(calls.map(call => call.endpoint), ["/api/status"]);
});

test("canny rejects invalid groups before any request and sends the trimmed group", async t => {
	const calls = studio(t, {
		"/api/status": { capabilities: { controlnet_canny: true, vision: false } },
		"/api/generate": renderJob, [`/api/jobs/${renderId}`]: renderJob, ...imageReply(),
	});
	await assert.rejects(canny({ attachment: 1, prompt, group: " \t " }), /group 不能为空/);
	await assert.rejects(canny({ attachment: 1, prompt, group: "帆船\x01" }), /group 不能包含控制字符/);
	await assert.rejects(canny({ attachment: 1, prompt, group: "帆船\x7f" }), /group 不能包含控制字符/);
	assert.deepEqual(calls, []);
	await canny({ attachment: 1, prompt, group: "  剪纸组  " });
	assert.equal(calls.find(call => call.endpoint === "/api/generate").body.group, "剪纸组");
});

test("a blank vision question is rejected before fetching the source", async t => {
	const calls = studio(t, {});
	await assert.rejects(tools.get("z_image_vision").execute("blank-question", { attachment: 1, question: " \n " }),
		/question 不能为空/);
	assert.deepEqual(calls, []);
});

test("image paths cannot escape the project directory", async t => {
	const base = await mkdtemp(join(tmpdir(), "pi-image-escape-test-"));
	const projectDir = join(base, "project");
	await mkdir(projectDir);
	await writeFile(join(base, "outside.png"), Buffer.from(image, "base64"));
	await symlink(join(base, "outside.png"), join(projectDir, "escape.png"));
	t.after(async () => {
		await unlink(join(projectDir, "escape.png"));
		await unlink(join(base, "outside.png"));
		await rmdir(projectDir);
		await rmdir(base);
	});
	const calls = studio(t, {});
	const { session, faux, ask, reply, call } = await scriptedSession(t, projectDir);
	faux.setResponses([
		reply([
			call("z_image_vision", { image_path: "../outside.png", question: "看图。" }),
			call("z_image_vision", { image_path: "escape.png", question: "再看这张。" }),
		]),
		reply("路径被拒绝。"),
	]);
	await ask("读取项目外的图。", 0);
	assert.deepEqual(calls, []);
	const results = session.messages.filter(message => message.role === "toolResult");
	assert.deepEqual(results.map(message => message.isError), [true, true]);
	for (const result of results) assert.match(result.content[0].text, /源图必须位于当前 Pi 项目目录内/);
});
