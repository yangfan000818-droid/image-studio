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

function generationTool(name: string, label: string, edit: boolean) {
	return defineTool({
		name,
		label,
		description: edit
			? "本地图生图。提供项目内图片路径 image_path 或历史图片的 image_id，二选一。image_strength 是原图保留度，越高越接近原图。"
			: "使用 7860 上的本地 Z-Image-Turbo 根据提示词生成图片。",
		executionMode: "sequential",
		parameters: Type.Object({
			prompt: Type.String({ minLength: 1, maxLength: 3000 }),
			image_path: Type.Optional(Type.String({ minLength: 1, maxLength: 2048 })),
			image_id: Type.Optional(Type.String({ pattern: JOB_ID_PATTERN })),
			image_strength: Type.Optional(Type.Number({ minimum: 0, maximum: 1 })),
			width: Type.Optional(Type.Integer({ minimum: 512, maximum: 1536, multipleOf: 16 })),
			height: Type.Optional(Type.Integer({ minimum: 512, maximum: 1536, multipleOf: 16 })),
			steps: Type.Optional(Type.Integer({ minimum: 1, maximum: 20 })),
			seed: Type.Optional(Type.Integer({ minimum: 0, maximum: 4294967295 })),
		}),
		async execute(_toolCallId, params, signal, onUpdate, ctx) {
			const clientId = randomUUID();
			let data: string | undefined;
			if (edit) {
				if (Boolean(params.image_path) === Boolean(params.image_id)) throw new Error("图生图需要 image_path 或 image_id，二选一");
				if (params.image_path) data = await imageData(params.image_path, ctx.cwd);
				if (params.image_id) data = "data:image/png;base64," + await resultImage(params.image_id, signal);
			} else if (params.image_path || params.image_id) {
				throw new Error("文生图不接受参考图");
			}
			if (signal?.aborted) throw new DOMException("已取消", "AbortError");
			let job: Job;
			try {
				job = asJob(await request("/api/generate", {
					method: "POST",
					headers: { "content-type": "application/json" },
					signal,
					body: JSON.stringify({
						prompt: params.prompt, width: params.width, height: params.height,
						steps: params.steps, seed: params.seed, image_data: data ?? null,
						image_strength: params.image_strength ?? 0.75, client_id: clientId,
					}),
				}));
				if (signal?.aborted) throw new DOMException("已取消", "AbortError");
			} catch (error) {
				await cancelClient(clientId);
				if (signal?.aborted) throw new DOMException("已取消", "AbortError");
				throw error;
			}
			const finished = await waitForJob(job.id, signal, onUpdate);
			if (finished.state !== "done") {
				const message = typeof finished.message === "string" ? finished.message : `任务 ${finished.state}`;
				throw new Error(message);
			}
			const image = await resultImage(job.id, signal);
			return {
				content: [
					{ type: "text", text: `已生成 ${job.id}，${finished.width}×${finished.height}，查看 http://127.0.0.1:7860` },
					{ type: "image", data: image, mimeType: "image/png" },
				],
				details: finished,
			};
		},
	});
}

export default function (pi: ExtensionAPI) {
	pi.registerTool(generationTool("z_image_generate", "Z-Image 文生图", false));
	pi.registerTool(generationTool("z_image_edit", "Z-Image 图生图", true));
	pi.registerTool(defineTool({
		name: "z_image_status",
		label: "Z-Image 状态",
		description: "查看本机 7860 的当前任务和最近生成记录。",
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
