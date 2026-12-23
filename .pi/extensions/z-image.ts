import { readFile, realpath, stat } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import path from "node:path";
import { defineTool, type AgentToolUpdateCallback, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const BASE_URL = "http://127.0.0.1:7860";
const MAX_SOURCE_BYTES = 12 * 1024 * 1024;
const CANCEL_TIMEOUT_MS = 5000;
const JOB_ID_PATTERN = "^[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$";
const JOB_ID_REGEX = new RegExp(JOB_ID_PATTERN);
const JOB_STATES = new Set([
	"queued", "preparing", "unloading_model", "waiting", "waiting_model",
	"loading", "generating", "saving", "stopping", "done", "error", "cancelled",
]);
const TERMINAL_STATES = new Set(["done", "error", "cancelled"]);
const COLORS = ["红", "橙", "金", "黄", "绿", "青", "蓝", "紫", "粉"] as const;
const reviewFields = {
	check_color: Type.Optional(Type.Enum(COLORS, {
		type: "string", description: "必须明显可见的鲜明主色，填单个汉字，例如蓝。微小点缀或灰白色不用。",
	})),
	check_box: Type.Optional(Type.Array(Type.Integer({ minimum: 0, maximum: 100 }), {
		minItems: 4, maxItems: 4, description: "可选，按图片百分比指定检查区域 [左,上,右,下]，默认整图。",
	})),
};
const sourceTypes: Record<string, string> = {
	".png": "image/png",
	".jpg": "image/jpeg",
	".jpeg": "image/jpeg",
	".webp": "image/webp",
};
type JsonObject = Record<string, unknown>;
type Job = JsonObject & { id: string; state: string };

function isObject(value: unknown): value is JsonObject {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isValidJobId(value: unknown): value is string {
	return typeof value === "string" && JOB_ID_REGEX.test(value);
}

function asJob(value: unknown): Job {
	if (!isObject(value) || !isValidJobId(value.id)) {
		throw new Error("Z-Image 服务返回了无效任务状态");
	}
	const state = value.state;
	if (typeof state !== "string" || !JOB_STATES.has(state)) {
		throw new Error("Z-Image 服务返回了无效任务状态");
	}
	return value as Job;
}

function withTimeout(signal: AbortSignal | undefined, ms: number): AbortSignal {
	const timeout = AbortSignal.timeout(ms);
	return signal ? AbortSignal.any([signal, timeout]) : timeout;
}

async function request(pathname: string, options: RequestInit = {}) {
	const response = await fetch(new URL(pathname, BASE_URL), {
		...options, redirect: "error",
	});
	let body: unknown;
	try {
		body = await response.json();
	} catch (error) {
		if (error instanceof DOMException && error.name === "AbortError") throw error;
		if (response.ok) throw new Error("Z-Image 服务响应无效");
		body = {};
	}
	if (!response.ok) {
		const detail = isObject(body) && typeof body.detail === "string"
			? body.detail : `Z-Image 服务返回 ${response.status}`;
		throw new Error(detail);
	}
	return body;
}

async function cancelClient(clientId: string) {
	await request("/api/cancel-by-client/" + encodeURIComponent(clientId), {
		method: "POST", signal: AbortSignal.timeout(CANCEL_TIMEOUT_MS),
	}).catch(() => undefined);
}

async function cancelJob(id: string) {
	await request(`/api/cancel/${encodeURIComponent(id)}`, {
		method: "POST", signal: AbortSignal.timeout(CANCEL_TIMEOUT_MS),
	}).catch(() => undefined);
}

async function resultImage(id: string, signal?: AbortSignal) {
	if (!isValidJobId(id)) throw new Error("图片 ID 无效");
	const response = await fetch(new URL(`/images/${id}/image.png`, BASE_URL), { signal, redirect: "error" });
	if (!response.ok || response.headers.get("content-type") !== "image/png") throw new Error("生成图片读取失败");
	if (Number(response.headers.get("content-length")) > MAX_SOURCE_BYTES) throw new Error("图片超过 12 MiB");
	const bytes = Buffer.from(await response.arrayBuffer());
	if (!bytes.length || bytes.length > MAX_SOURCE_BYTES) throw new Error("图片必须在 12 MiB 以内");
	return bytes.toString("base64");
}

async function imageData(imagePath: string, cwd: string) {
	const root = await realpath(cwd);
	const resolved = await realpath(path.resolve(root, imagePath));
	if (!resolved.startsWith(root + path.sep)) throw new Error("源图必须位于当前 Pi 项目目录内");
	const type = sourceTypes[path.extname(resolved).toLowerCase()];
	if (!type) throw new Error("仅支持 PNG、JPEG 或 WebP 源图");
	const file = await stat(resolved);
	if (!file.isFile() || file.size < 1 || file.size > MAX_SOURCE_BYTES) throw new Error("源图必须在 12 MiB 以内");
	const bytes = await readFile(resolved);
	if (!bytes.length || bytes.length > MAX_SOURCE_BYTES) throw new Error("源图必须在 12 MiB 以内");
	return `data:${type};base64,${bytes.toString("base64")}`;
}

function reviewQuery(box?: number[]) {
	if (!box) return "";
	const [left, top, right, bottom] = box;
	if (left >= right || top >= bottom) throw new Error("复核区域需要左小于右、上小于下");
	return `?left=${left}&top=${top}&right=${right}&bottom=${bottom}`;
}

async function reviewColors(id: string, query: string, color?: string, signal?: AbortSignal) {
	let result: unknown;
	try {
		result = await request(`/api/jobs/${id}/colors${query}`, { signal: withTimeout(signal, 5000) });
	} catch (error) {
		if (signal?.aborted) throw error;
		// A saved image remains available if an older or busy Studio cannot review it.
	}
	const values = isObject(result) && result.id === id ? result.coverage : undefined;
	const valid = (v: unknown) => typeof v === "number" && v >= 0 && v <= 100;
	if (!isObject(values) || !COLORS.every(key => valid(values[key]))) {
		return { missing: null, text: "颜色复核不可用，请说明未核实，停止自动补画。" };
	}
	const coverage = values as Record<string, number>;
	const palette = COLORS.map(key => `${key}${coverage[key]}%`).join(" ");
	const missing = color ? coverage[color] < 0.1 : null;
	const verdict = missing ? `${color}色不足 0.1%，未达到明显可见的要求。`
		: "色相范围有重叠，背景同色也会计入。";
	return { missing, coverage, text: `${query ? "选区" : "整图"}色相占比 ${palette}。\n${verdict}` };
}

function reviewInstruction(vision: boolean | undefined) {
	return vision
		? "请根据成品逐项核对主体、颜色和其他要求。"
		: "纯文本模式。缺色时报告不符合。检出颜色时只报告测量值，明确说明主体颜色及造型待看图确认，禁止猜测是否达成或估计成功概率。";
}

async function waitForJob(id: string, signal: AbortSignal | undefined, onUpdate: AgentToolUpdateCallback<Job> | undefined) {
	let cancellation: Promise<void> | undefined;
	let failures = 0;
	const cancel = () => {
		cancellation ??= cancelJob(id);
		return cancellation;
	};
	signal?.addEventListener("abort", cancel, { once: true });
	try {
		while (!signal?.aborted) {
			let value: unknown;
			try {
				value = await request(`/api/jobs/${encodeURIComponent(id)}`, { signal });
			} catch (error) {
				if (error instanceof Error && error.message.includes("404")) throw new Error("找不到生成任务");
				if (signal?.aborted) throw error;
				failures++;
				if (failures >= 3) {
					await cancel();
					throw new Error(`任务 ${id} 暂时无法跟踪，已请求取消，请在 7860 查看状态`);
				}
				await new Promise(resolve => setTimeout(resolve, failures * 500));
				continue;
			}
			let job: Job;
			try {
				job = asJob(value);
			} catch {
				await cancel();
				throw new Error(`任务 ${id} 返回了无效状态，已请求取消，请在 7860 查看状态`);
			}
			failures = 0;
			if (job.id !== id) {
				await cancel();
				throw new Error(`任务 ${id} 返回了无效状态，已请求取消，请在 7860 查看状态`);
			}
			const state = job.state === "unloading_model" ? "卸载已加载模型"
				: job.state === "waiting_model" || job.state === "waiting" ? "等待 Qwen4 释放内存"
				: job.state === "preparing" ? "准备源图"
				: job.state === "loading" ? "加载生图模型"
				: job.state === "generating" ? `生成 ${job.progress_step ?? job.step}/${job.progress_steps ?? job.steps}` : job.state;
			onUpdate?.({ content: [{ type: "text", text: `${state} · ${id}` }], details: job });
			if (TERMINAL_STATES.has(job.state)) return job;
			await new Promise<void>((resolve, reject) => {
				const finish = () => { signal?.removeEventListener("abort", abort); resolve(); };
				const timer = setTimeout(finish, 800);
				const abort = () => { clearTimeout(timer); signal?.removeEventListener("abort", abort); reject(new DOMException("已取消", "AbortError")); };
				signal?.addEventListener("abort", abort, { once: true });
			});
		}
		await cancel();
		throw new DOMException("已取消", "AbortError");
	} catch (error) {
		if (signal?.aborted) {
			await cancel();
			throw new DOMException("已取消", "AbortError");
		}
		throw error;
	} finally {
		signal?.removeEventListener("abort", cancel);
	}
}

async function renderOnce(settings: JsonObject, signal: AbortSignal | undefined, onUpdate: AgentToolUpdateCallback<Job> | undefined) {
	signal?.throwIfAborted();
	const clientId = randomUUID();
	let job: Job;
	try {
		job = asJob(await request("/api/generate", {
			method: "POST",
			headers: { "content-type": "application/json" },
			signal,
			body: JSON.stringify({ ...settings, client_id: clientId }),
		}));
		signal?.throwIfAborted();
	} catch (error) {
		await cancelClient(clientId);
		if (signal?.aborted) throw new DOMException("已取消", "AbortError");
		throw error;
	}
	const finished = await waitForJob(job.id, signal, onUpdate);
	if (finished.state !== "done") {
		throw new Error(typeof finished.message === "string" ? finished.message : `任务 ${finished.state}`);
	}
	return finished;
}

function generationTool(name: string, label: string, edit: boolean) {
	return defineTool({
		name,
		label,
		description: edit
			? "本地图生图。提供项目内图片路径 image_path 或历史图片的 image_id，二选一。描述要保留的结构和最终画面。image_strength 是原图保留度，越高越接近原图。可选 lora 指定画面风格，lora_scale 为强度。"
			: "使用 7860 上的本地 Z-Image-Turbo 根据提示词生成图片。可选 lora 指定画面风格，先用 z_image_status 查看可用 ID。",
		promptGuidelines: [
			`${name} 出图前读取项目技能 z-image，按需求写清主体关系、构图、媒介和画内文字。只写提示词时直接交付文本。明确要求鲜明主色时传 check_color，允许补画时配合不同的 retry_prompt。需要本地风格时传 lora 和可选 lora_scale，先用 z_image_status 查看可用 ID。按实际证据复核成品。`,
		],
		executionMode: "sequential",
		parameters: Type.Object({
			prompt: Type.String({ minLength: 1, maxLength: 3000 }),
			lora: Type.Optional(Type.String({
				minLength: 1, maxLength: 64,
				description: "传入 z_image_status 返回的 status.loras 中可用的画面风格 ID。",
			})),
			lora_scale: Type.Optional(Type.Number({
				exclusiveMinimum: 0, maximum: 1.5,
				description: "画面风格强度，省略时使用清单默认值。",
			})),
			...reviewFields,
			retry_prompt: Type.Optional(Type.String({
				minLength: 1, maxLength: 3000,
				description: "配合 check_color，目标色低于 0.1% 时用此新提示词补画一次，沿用原参考图及指定参数。限制只生成一次时省略。",
			})),
			image_path: Type.Optional(Type.String({ minLength: 1, maxLength: 2048 })),
			image_id: Type.Optional(Type.String({ pattern: JOB_ID_PATTERN })),
			image_strength: Type.Optional(Type.Number({ minimum: 0, maximum: 1 })),
			width: Type.Optional(Type.Integer({ minimum: 512, maximum: 1536, multipleOf: 16 })),
			height: Type.Optional(Type.Integer({ minimum: 512, maximum: 1536, multipleOf: 16 })),
			steps: Type.Optional(Type.Integer({ minimum: 1, maximum: 20 })),
			seed: Type.Optional(Type.Integer({ minimum: 0, maximum: 4294967295 })),
		}),
		async execute(_toolCallId, params, signal, onUpdate, ctx) {
			const query = reviewQuery(params.check_box);
			const retry = params.retry_prompt?.trim();
			if (params.retry_prompt !== undefined && (!params.check_color || !retry || retry === params.prompt.trim())) {
				throw new Error("补画需要 check_color 和不同于原提示词的 retry_prompt");
			}
			const lora = params.lora === undefined ? undefined : params.lora.trim();
			if (params.lora !== undefined && !lora) throw new Error("lora 不能为空");
			if (params.lora_scale !== undefined && lora === undefined) throw new Error("lora_scale 需要同时提供 lora");
			let data: string | undefined;
			if (edit) {
				if (Boolean(params.image_path) === Boolean(params.image_id)) throw new Error("图生图需要 image_path 或 image_id，二选一");
				if (params.image_path) data = await imageData(params.image_path, ctx.cwd);
				if (params.image_id) data = "data:image/png;base64," + await resultImage(params.image_id, signal);
			} else if (params.image_path || params.image_id) {
				throw new Error("文生图不接受参考图");
			}
			const settings: JsonObject = {
				prompt: params.prompt, width: params.width, height: params.height,
				steps: params.steps, seed: params.seed, image_data: data ?? null,
				image_strength: params.image_strength ?? 0.75,
			};
			if (lora !== undefined) {
				settings.lora = lora;
				if (params.lora_scale !== undefined) settings.lora_scale = params.lora_scale;
			}
			let finished = await renderOnce(settings, signal, onUpdate);
			let review = await reviewColors(finished.id, query, params.check_color, signal);
			let note = "";
			if (review.missing && retry) {
				note = `首图 ${finished.id} 的${params.check_color}色不足 0.1%，已补画一次。停止重试。\n`;
				onUpdate?.({ content: [{ type: "text", text: `缺少${params.check_color}色，正在补画 1/1` }], details: finished });
				try {
					finished = await renderOnce({ ...settings, prompt: retry }, signal, onUpdate);
				} catch (error) {
					if (signal?.aborted) throw error;
					throw new Error(`首图 ${finished.id} 已保存，补画未完成，停止重试。${error instanceof Error ? error.message : ""}`);
				}
				review = await reviewColors(finished.id, query, params.check_color, signal);
			}
			const image = await resultImage(finished.id, signal);
			const style = finished.lora ? `，LoRA ${finished.lora} 强度 ${finished.lora_scale}` : "";
			return {
				content: [
					{ type: "text", text: [
						`${note}已生成 ${finished.id}，${finished.width}×${finished.height}${style}，查看 ${BASE_URL}/images/${finished.id}/image.png`,
						review.text, reviewInstruction(ctx.model?.input.includes("image")),
					].join("\n") },
					{ type: "image", data: image, mimeType: "image/png" },
				],
				details: { ...finished, review },
			};
		},
	});
}

export default function (pi: ExtensionAPI) {
	pi.registerTool(generationTool("z_image_generate", "Z-Image 文生图", false));
	pi.registerTool(generationTool("z_image_edit", "Z-Image 图生图", true));
	pi.registerTool(defineTool({
		name: "z_image_review",
		label: "Z-Image 复核",
		description: "读取历史图片和色相占比，可用 check_box 限定区域。纯文本模型仅能核对颜色统计。",
		parameters: Type.Object({ image_id: Type.String({ pattern: JOB_ID_PATTERN }), ...reviewFields }),
		async execute(_toolCallId, params, signal, _onUpdate, ctx) {
			const query = reviewQuery(params.check_box);
			const image = await resultImage(params.image_id, signal);
			const review = await reviewColors(params.image_id, query, params.check_color, signal);
			return {
				content: [
					{ type: "text", text: `复核 ${params.image_id}\n${review.text}\n${reviewInstruction(ctx.model?.input.includes("image"))}` },
					{ type: "image", data: image, mimeType: "image/png" },
				],
				details: review,
			};
		},
	}));
	pi.registerTool(defineTool({
		name: "z_image_status",
		label: "Z-Image 状态",
		description: "查看本机 7860 的当前任务、可用画面风格和最近生成记录。",
		parameters: Type.Object({}),
		async execute(_toolCallId, _params, signal) {
			const [statusValue, historyValue] = await Promise.all([
				request("/api/status", { signal }), request("/api/history", { signal }),
			]);
			if (!isObject(statusValue) || !("job" in statusValue)) throw new Error("Z-Image 服务返回了无效状态");
			const status = { ...statusValue, job: statusValue.job === null ? null : asJob(statusValue.job) };
			if (!Array.isArray(historyValue)) throw new Error("Z-Image 服务返回了无效历史");
			const history = historyValue.slice(0, 10).map((item: unknown) => {
				if (!isObject(item) || !isValidJobId(item.id)) throw new Error("Z-Image 服务返回了无效历史记录");
				return item;
			});
			const details = { status, history };
			return { content: [{ type: "text", text: JSON.stringify(details, null, 2) }], details };
		},
	}));
	pi.registerTool(defineTool({
		name: "z_image_cancel",
		label: "取消 Z-Image",
		description: "取消当前 7860 生图任务。",
		parameters: Type.Object({ id: Type.String({ pattern: JOB_ID_PATTERN }) }),
		async execute(_toolCallId, params, signal) {
			const deadline = withTimeout(signal, 25000);
			let job: Job;
			try {
				job = asJob(await request(`/api/cancel/${params.id}`, { method: "POST", signal: deadline }));
			} catch (error) {
				if (!deadline.aborted || signal?.aborted) throw error;
				job = asJob(await request(`/api/jobs/${params.id}`, { signal: withTimeout(signal, CANCEL_TIMEOUT_MS) }));
			}
			if (job.id !== params.id) throw new Error("Z-Image 服务返回了不匹配的取消任务");
			return { content: [{ type: "text", text: JSON.stringify(job) }], details: job };
		},
	}));
}
