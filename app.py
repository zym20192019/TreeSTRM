import os, sys, re, time, json, asyncio, threading, requests, subprocess, urllib.parse, shlex, secrets, hmac
from urllib.parse import unquote
from typing import Dict, List, Any, Optional
from fastapi import FastAPI, Request, BackgroundTasks, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from core.config import (
    BASE_DIR, CONFIG_FILE, DATA_DIR, LOGS_FILE, SPEED_FILE,
    DEFAULT_PROTECTED_CATEGORIES, COMPREHENSIVE_SUBTITLE_EXTS,
    DEFAULT_STREAM_PREFIX, DEFAULT_CD2_MOUNT_PATH, DEFAULT_OUTPUT_DIR, DEFAULT_ADULT_CID, DEFAULT_MOVIES_CID,
    ConfigModel, load_config, save_config, modify_config,
)
from core.events import push_log, live_log_messages, send_telegram_alert, get_dynamic_delay, MIN_SAFE_DELAY, LOG_DIR, init_load_recent_logs
from services.cloud115 import create_115_session, export_115_tree
from engine.reconciler import parse_tree_1to1, sync_strms_pure_1to1
from engine.nfo_builder import write_nfo_file
from engine.meta_rules import existing_titles, unique_title
from engine.ai_prompts import (DIR_SYSTEM, ITEM_SYSTEM, assemble_meta, build_dir_prompt, build_fallback_prompt,
                               build_item_prompt, category_of, dir_context, normalize_item, parse_json_object)
from engine.ai_http import post_with_backend_wait
from engine.ai_regen import list_regen_targets, regen_folder
from engine.ai_repair import find_pending_nfos, repair_pending_nfos, mark_ledger_repaired

AI_FAILURE_LEDGER_FILE = os.path.join(DATA_DIR, "ai_failure_batches.json")
# AI 请求读超时：40 个文件一批时 deepseek 常需 30~60 秒，原先 30 秒导致整批降级
AI_DIR_READ_TIMEOUT = 120
AI_BATCH_READ_TIMEOUT = 90  # 下限；实际按批大小放宽，见 _batch_read_timeout
AI_SPLIT_BATCH_SIZE = 10


def _ai_post(url: str, **kw):
    """AI 请求统一入口：连不上后端时最多等 3 分钟（隧道断线自动重连），见 engine/ai_http.py。"""
    return post_with_backend_wait(url, log=push_log, **kw)
# 抽封面确认损坏的文件：期限内治理直接跳过，避免每轮都从 115 重复拉取（流控）
COVER_FAILURE_FILE = os.path.join(DATA_DIR, "cover_failures.json")
COVER_FAILURE_SKIP_DAYS = 30
_cover_failure_lock = threading.Lock()


def _load_cover_failures() -> Dict[str, dict]:
    try:
        with open(COVER_FAILURE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _update_cover_failure(target: str, entry: Optional[dict]):
    """entry 为 None 时移除记录（抽帧已成功）"""
    with _cover_failure_lock:
        data = _load_cover_failures()
        if entry is None:
            if target not in data:
                return
            data.pop(target, None)
        else:
            data[target] = entry
        tmp = COVER_FAILURE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, COVER_FAILURE_FILE)


def _is_known_broken(failures: Dict[str, dict], target: str) -> bool:
    entry = failures.get(target)
    return bool(entry) and time.time() - float(entry.get("ts", 0)) < COVER_FAILURE_SKIP_DAYS * 86400

os.makedirs(BASE_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)
init_load_recent_logs()

sync_progress = {
    "is_syncing": False,
    "rule_name": "",
    "stage": "就绪",
    "total": 0,
    "processed": 0,
    "created": 0,
    "deleted": 0,
    "skipped": 0,
    "elapsed": 0.0
}

from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

governance_queue: List[dict] = []
current_running_job: Optional[dict] = None

# 治理队列持久化：服务重启后按「正在跑的 + 排队的」原顺序自动恢复（已补好的条目重跑时会被跳过）
QUEUE_STATE_FILE = os.path.join(DATA_DIR, "governance_queue.json")
_queue_state_lock = threading.Lock()


def _save_queue_state(running: Optional[dict] = None):
    try:
        with _queue_state_lock:
            state = {"running": running, "queue": list(governance_queue), "saved_at": time.time()}
            tmp = QUEUE_STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=1)
            os.replace(tmp, QUEUE_STATE_FILE)
    except Exception:
        pass


def _load_queue_state() -> List[dict]:
    try:
        with open(QUEUE_STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return []
    jobs, seen = [], set()
    for job in ([state.get("running")] if state.get("running") else []) + list(state.get("queue") or []):
        cat = job.get("category") if isinstance(job, dict) else None
        if cat and cat not in seen:
            seen.add(cat)
            jobs.append(job)
    return jobs


# CD2 抽帧并发：config.cover_threads 路并行（1~MAX_COVER_WORKERS），
# 但「开始读一个新文件」全局至少间隔流控底线（默认 2s），CD2 向 115 申请下载地址的频率不随并发上升。
MAX_COVER_WORKERS = 4


def _cover_workers(cfg: dict) -> int:
    try:
        n = int(cfg.get("cover_threads", 1))
    except (TypeError, ValueError):
        n = 1
    return max(1, min(MAX_COVER_WORKERS, n))


class _StartGate:
    """多线程共用的起步闸门：相邻两次放行至少间隔 interval 秒"""

    def __init__(self, interval: float):
        self.interval = interval
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self):
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.interval
        if start > now:
            time.sleep(start - now)

gov_progress = {
    "is_running": False,
    "category": "",
    "stage": "就绪",
    "total_videos": 0,
    "processed_videos": 0,
    "covers_extracted": 0,
    "nfos_generated": 0,
    "ai_batches_done": 0,
    "elapsed": 0.0,
    "queue_length": 0,
    "is_paused_for_captcha": False,
    "recent_success_streak": 0,
    "total_api_calls": 0
}

_history_lock = threading.Lock()
_history_cache: Optional[list] = None

def _read_history_file() -> list:
    if os.path.exists(LOGS_FILE):
        try:
            with open(LOGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []

def load_history() -> list:
    """history.json 只由本进程写入，内存缓存后 /api/status 轮询不再读盘"""
    global _history_cache
    with _history_lock:
        if _history_cache is None:
            _history_cache = _read_history_file()
        return list(_history_cache)

def append_history(entry: dict):
    global _history_cache
    with _history_lock:
        current = _history_cache if _history_cache is not None else _read_history_file()
        hist = ([entry] + current)[:50]
        tmp_path = LOGS_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, LOGS_FILE)
        _history_cache = hist

# ---------- 智能文字语义与 AI 标签治理核心 ----------

def _nfo_title(nfo_path: str) -> Optional[str]:
    """读取已有 NFO 的标题，用于同目录新标题去重；解析失败返回 None。"""
    try:
        with open(nfo_path, "r", encoding="utf-8", errors="ignore") as f:
            m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", f.read(), re.S)
        return m.group(1) if m else None
    except OSError:
        return None


def call_ai_auditor(folder_name: str, file_names: List[str], ai_cfg: dict) -> Optional[dict]:
    """目录级 AI 审批：失败重试 2 次，仍失败记录账本并规则降级。"""
    if not ai_cfg.get("enabled") or not ai_cfg.get("api_key"):
        return None

    api_base = (ai_cfg.get("api_base") or "https://openrouter.ai/api/v1").rstrip("/")
    api_key = ai_cfg.get("api_key")
    model = ai_cfg.get("model") or "minimax/minimax-m2.7:free"
    sample_files = file_names[:60]
    prompt = build_dir_prompt(folder_name, sample_files)
    last_error = "unknown error"
    for attempt in range(1, 3):
        try:
            url = f"{api_base}/chat/completions"
            headers = {"Authorization": f"Bearer {api_key}", "HTTP-Referer": "https://github.com/treestrm", "X-Title": "TreeSTRM", "Content-Type": "application/json"}
            data = {"model": model, "messages": [{"role": "system", "content": DIR_SYSTEM}, {"role": "user", "content": prompt}], "temperature": 0,
                    **(ai_cfg.get("extra_body") or {})}
            resp = _ai_post(url, headers=headers, json=data, timeout=(10, AI_DIR_READ_TIMEOUT)).json()
            choices = resp.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                raise ValueError("AI response choices is empty")
            message = choices[0].get("message") or {}
            content = message.get("content") or ""
            json_match = re.search(r'\{.*\}', content, re.DOTALL)
            if not json_match:
                raise ValueError("AI response contains no JSON object")
            parsed = json.loads(json_match.group(0))
            if not isinstance(parsed, dict):
                raise ValueError("AI response JSON is not an object")
            if attempt > 1:
                push_log(f"✅ AI 目录审批重试成功: {folder_name}（第{attempt}次）")
            return parsed
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            push_log(f"⚠️ AI 目录审批第{attempt}/2次失败: {folder_name}: {last_error[:180]}")
            if attempt < 2:
                time.sleep(2)
    _record_ai_failure(folder_name, sample_files, last_error, 2, fallback=True)
    push_log(f"❌ AI 目录审批最终失败，已记录并规则降级: {folder_name}")
    return None

def _record_ai_failure(folder_hint: str, file_names: List[str], error: str, attempts: int, fallback: bool = True):
    """持久化记录最终失败批次，禁止失败请求被静默当成成功。"""
    record = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "folder": folder_hint,
        "files": list(file_names),
        "error": str(error)[:500],
        "attempts": attempts,
        "fallback_nfo": fallback,
        "status": "pending_repair"
    }
    records = []
    try:
        if os.path.exists(AI_FAILURE_LEDGER_FILE):
            with open(AI_FAILURE_LEDGER_FILE, "r", encoding="utf-8") as f:
                records = json.load(f)
            if not isinstance(records, list):
                records = []
    except Exception:
        records = []
    records.append(record)
    with open(AI_FAILURE_LEDGER_FILE, "w", encoding="utf-8") as f:
        json.dump(records[-5000:], f, ensure_ascii=False, indent=2)
    return record


def _batch_read_timeout(n: int) -> int:
    """推理模型每条约 3 秒、并发时更慢：10 条≈140s，40 条封顶 300s。"""
    return max(AI_BATCH_READ_TIMEOUT, min(300, 60 + 8 * n))


def call_ai_item_auditor(file_names: List[str], folder_hint: str, ai_cfg: dict, _allow_split: bool = True,
                         failed_paths: Optional[set] = None, ctx: Optional[dict] = None) -> Dict[str, dict]:
    """请求文件级 AI（按序号索引映射机制，一次性支持 50 个直推，0 误判、0 漏项）。
    failed_paths: 若提供，最终失败批次的文件路径会加入该集合（替代读取失败账本做长度差，账本封顶 5000 条后差值恒为 0）。
    ctx: 目录级 AI 结果（studio/actors/common_tags），告诉模型哪些是人名、哪些标签已有。
    """
    if not ai_cfg.get("enabled") or not ai_cfg.get("api_key") or not file_names:
        return {}

    api_base = (ai_cfg.get("api_base") or "https://openrouter.ai/api/v1").rstrip("/")
    api_key = ai_cfg.get("api_key")
    model = ai_cfg.get("model") or "gemini-3.1-flash-lite"
    prompt = build_item_prompt(folder_hint, file_names, ctx)

    last_error = "unknown error"
    for attempt in range(1, 3):
        try:
            url = f"{api_base}/chat/completions"
            headers = {"Authorization": f"Bearer {api_key}", "HTTP-Referer": "https://github.com/treestrm", "X-Title": "TreeSTRM", "Content-Type": "application/json"}
            data = {"model": model, "messages": [{"role": "system", "content": ITEM_SYSTEM}, {"role": "user", "content": prompt}], "temperature": 0,
                    **(ai_cfg.get("extra_body") or {})}
            resp = _ai_post(url, headers=headers, json=data, timeout=(10, _batch_read_timeout(len(file_names)))).json()
            choices = resp.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                raise ValueError("AI response choices is empty")
            message = choices[0].get("message") or {}
            content = message.get("content") or ""
            if not isinstance(content, str) or not content.strip():
                raise ValueError("AI response content is empty")
            parsed = parse_json_object(content)

            # 通过序号严格 1:1 反向映射回原始完整路径；缩写键（t/g/a/s）与省略的标题在 normalize_item 里还原
            result_map = {}
            for i, fn in enumerate(file_names):
                item = normalize_item(parsed.get(str(i + 1)), fn)
                if item:
                    result_map[fn] = item

            if attempt > 1:
                push_log(f"✅ AI 文件批次重试成功: {folder_hint} ({len(file_names)}个，第{attempt}次)")
            return result_map
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            push_log(f"⚠️ AI 文件批次第{attempt}/2次失败: {folder_hint} ({len(file_names)}个): {last_error[:180]}")
            if attempt < 2:
                time.sleep(2)

    # 整批失败（多为大批次读超时）时拆成小批重试；以前阈值等于默认批大小 40，实际从不触发
    if _allow_split and len(file_names) > AI_SPLIT_BATCH_SIZE:
        push_log(f"🔻 AI 批次连续失败，拆分重试: {folder_hint} {len(file_names)} -> {AI_SPLIT_BATCH_SIZE}/批")
        merged = {}
        for start in range(0, len(file_names), AI_SPLIT_BATCH_SIZE):
            merged.update(call_ai_item_auditor(file_names[start:start + AI_SPLIT_BATCH_SIZE], folder_hint, ai_cfg, _allow_split=False,
                                               failed_paths=failed_paths, ctx=ctx))
        return merged

    _record_ai_failure(folder_hint, file_names, last_error, 2)
    if failed_paths is not None:
        failed_paths.update(file_names)
    push_log(f"❌ AI 文件批次最终失败，已记录并降级生成 NFO: {folder_hint} ({len(file_names)}个)")
    return {}

def call_ai_translation_fallback(file_names: List[str], folder_hint: str, ai_cfg: dict) -> Dict[str, dict]:
    """最后兜底：采用【数字序号索引映射机制 (Index-based Mapping)】。
    彻底杜绝大模型微调乱码字符、逗号网址([gaobei,com]→[gaobei.com])或多余空格导致的 Key 丢失与对账失败。
    """
    if not file_names or not ai_cfg.get("enabled") or not ai_cfg.get("api_key"):
        return {}
    api_base = (ai_cfg.get("api_base") or "https://openrouter.ai/api/v1").rstrip("/")
    api_key = ai_cfg.get("api_key")
    model = ai_cfg.get("fallback_model") or ai_cfg.get("model") or "gemini-3.5-flash-lite"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    result: Dict[str, dict] = {}

    def request_json(system_text: str, user_text: str):
        last_error = "unknown error"
        for attempt in range(1, 3):
            try:
                resp = _ai_post(
                    f"{api_base}/chat/completions",
                    headers=headers,
                    json={"model": model, "messages": [
                        {"role": "system", "content": system_text},
                        {"role": "user", "content": user_text},
                    ], "temperature": 0, **(ai_cfg.get("extra_body") or {})},
                    timeout=90,
                ).json()
                choices = resp.get("choices") or []
                if not choices or not isinstance(choices[0], dict):
                    raise ValueError("AI response choices is empty")
                content = (choices[0].get("message") or {}).get("content") or ""
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("AI response content is empty")
                return parse_json_object(content)
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < 2:
                    time.sleep(2)
        raise ValueError(last_error)

    for start in range(0, len(file_names), 10):
        batch = file_names[start:start + 10]
        try:
            translation_prompt = (
                "这是媒体库文件路径翻译任务。请把以下视频文件名中的日文/英文/韩文翻译成简洁、客观的中文标题，"
                "不扩写、不描述画面、不生成色情内容。严格按编号(1, 2, ...)作为 JSON 键，输出格式：\n"
                "{\"1\":{\"中文标题\":\"...\"}, \"2\":{\"中文标题\":\"...\"}}。\n待处理列表：\n"
                + "\n".join(f"{i+1}. {path}" for i, path in enumerate(batch))
            )
            translated = request_json(
                "你是文件名翻译器，严格按编号输出合法 JSON 对象。",
                translation_prompt,
            )

            title_rows = []
            for i, path in enumerate(batch):
                idx_key = str(i + 1)
                t_obj = translated.get(idx_key) or translated.get(i + 1)
                title = (t_obj or {}).get("中文标题") if isinstance(t_obj, dict) else None
                if not isinstance(title, str) or not title.strip():
                    title = os.path.splitext(os.path.basename(path))[0]
                title_rows.append(f"{i+1}. 原路径: {path} -> 中文标题: {title}")

            metadata = request_json(ITEM_SYSTEM, build_fallback_prompt(title_rows))
            for i, path in enumerate(batch):
                idx_key = str(i + 1)
                item = normalize_item(metadata.get(idx_key), path)
                if item:
                    result[path] = item
            push_log(f"✅ AI 翻译兜底成功: {folder_hint} ({len(batch)}个)")
        except Exception as exc:
            _record_ai_failure(f"{folder_hint} [翻译兜底]", batch, str(exc), 2, fallback=False)
            push_log(f"❌ AI 翻译兜底失败，相关 NFO 保持缺失: {folder_hint} ({len(batch)}个): {str(exc)[:180]}")
    return result

# ----------------- CD2 本地通道 Fast Seek 抽帧核心 (0 验证码、0 拦截、0.9s 秒级出图) -----------------

from engine.cd2_extractor import extract_cover_by_cd2, probe_media_info, update_nfo_with_streamdetails, map_to_cd2_path, resolve_cd2_path


def has_streamdetails_in_nfo(nfo_path: str) -> bool:
    """严格判定 NFO 是否已同时含有有效的视频流与音频流编码信息"""
    if not nfo_path or not os.path.exists(nfo_path):
        return False
    try:
        with open(nfo_path, "r", encoding="utf-8", errors="ignore") as f:
            chunk = f.read(8192)
            has_video = "<video>" in chunk and "<codec>" in chunk
            has_audio = "<audio>" in chunk and "<codec>" in chunk
            return has_video and has_audio
    except Exception:
        return False
def is_subtitle_strm(strm_path: str, filename: str) -> bool:
    """仅通过文件名与后缀判定，严格禁止打开 strm 产生远程网络 IO"""
    lower_fn = filename.lower()
    if not lower_fn.endswith('.strm'):
        return False
    base_fn = filename[:-5]
    m = re.search(r'\(([^)]+)\)$', base_fn)
    if m:
        ext_candidate = '.' + m.group(1).lower()
        return ext_candidate in COMPREHENSIVE_SUBTITLE_EXTS
    # 检查文件名本身是否带有字幕扩展名标识
    for sub_ext in COMPREHENSIVE_SUBTITLE_EXTS:
        if base_fn.lower().endswith(sub_ext):
            return True
    return False


# ----------------- 自动队列调度器 -----------------

gov_lock = threading.Lock()

def process_single_category_job(job: dict):
    """异常时也必须释放运行槽位，否则 queue_worker_loop 会永久认为有任务在跑，整条队列卡死"""
    global current_running_job
    try:
        _run_category_job(job)
    finally:
        current_running_job = None

def fast_scan_category_subbatches(base_cat_dir: str) -> Dict[str, List[str]]:
    """
    针对专区目录进行极速目录结构与文件集抓取。
    统一使用 fast_walk_files 穿透远程，杜绝 SSHFS 跨洋遍历卡死。
    """
    from core.fast_fs import fast_walk_files
    data = fast_walk_files(base_cat_dir)
    result = {}
    for root, files in data.items():
        if any(f.endswith('.strm') for f in files):
            result[root] = files
    return result


def _run_category_job(job: dict):
    global current_running_job
    category_name = job.get("category")
    extract_covers = job.get("extract_covers", True)
    probe_streams = job.get("probe_streams", False)
    max_items = job.get("max_items", 0)
    
    current_running_job = job
    gov_progress["is_running"] = True
    gov_progress["category"] = category_name
    gov_progress["stage"] = f"正在查漏补缺【{category_name}】"
    gov_progress["queue_length"] = len(governance_queue)
    gov_progress["is_paused_for_captcha"] = False
    start_t = time.time()
    
    current_delay = get_dynamic_delay()
    cfg = load_config()
    cover_workers = _cover_workers(cfg)
    push_log(f"======== 🚀 启动【{category_name}】CD2 高速无风控治理流水线 (流控: 每 {max(MIN_SAFE_DELAY, current_delay)}s 起读一个文件, 抽帧并发: {cover_workers}, 补流信息: {probe_streams}) ========")
    ai_cfg = cfg.get("ai_governance", {})
    cookie = cfg.get("cookie", "")
    session = create_115_session(cookie) if cookie else None
    
    base_cat_dir = os.path.join(cfg.get("default_output", "/Movies/TreeStrms"), "成人", category_name)
    if not os.path.exists(base_cat_dir):
        push_log(f"❌ 错误：专区路径不存在: {base_cat_dir}")
        current_running_job = None
        gov_progress["is_running"] = False
        return
        
    sub_batches: Dict[str, List[dict]] = {}
    total_v = 0
    missing_covers_count = 0
    missing_nfos_count = 0
    missing_streams_count = 0
    
    dir_files_map = fast_scan_category_subbatches(base_cat_dir)
    
    for root, files in dir_files_map.items():
        strms = [f for f in files if f.endswith('.strm')]
        if strms:
            # 内存集合极速匹配，严禁通过跨洋网络发起千万次 exists/stat IO 请求
            file_set = set(files)
            folder_items = []
            for sf in strms:
                base_fn = sf[:-5]
                m = re.search(r'\(([^)]+)\)$', base_fn)
                raw_ext = ('.' + m.group(1).lower()) if m else '.mp4'
                ext = m.group(1) if m else 'mp4'
                strm_full_path = os.path.join(root, sf)
                is_sub = is_subtitle_strm(strm_full_path, sf)
                
                poster_name = f"{base_fn}-poster.jpg"
                nfo_name = f"{base_fn}.nfo"
                poster = os.path.join(root, poster_name)
                nfo = os.path.join(root, nfo_name)
                
                # 内存快速判断，彻底避免触发 FUSE/SSHFS 跨洋单文件 lookup
                has_p = poster_name in file_set
                has_n = nfo_name in file_set
                has_s = False
                if probe_streams and has_n:
                    has_s = has_streamdetails_in_nfo(nfo)
                
                # 字幕文件不计入待补封面和待补 NFO 统计
                if not is_sub:
                    if not has_p: missing_covers_count += 1
                    if not has_n: missing_nfos_count += 1
                    if not has_s: missing_streams_count += 1
                
                folder_items.append({
                    "strm_path": os.path.join(root, sf),
                    "base_name": base_fn,
                    "ext": ext,
                    "is_sub": is_sub,
                    "poster_path": poster,
                    "thumb_path": os.path.join(root, f"{base_fn}-thumb.jpg"),
                    "nfo_path": nfo,
                    "has_poster": has_p,
                    "has_nfo": has_n,
                    "has_streamdetails": has_s
                })
            sub_batches[root] = folder_items
            total_v += len(folder_items)

    # 精准统计真正需要工作的条目数 (严格排除字幕文件)
    need_work_items = []
    for root, items in sub_batches.items():
        for it in items:
            if not it.get("is_sub", False):
                needs_work = (not it["has_nfo"]) or (extract_covers and not it["has_poster"]) or (probe_streams and not it["has_streamdetails"])
                if needs_work:
                    need_work_items.append((root, it))
                
    target_limit = len(need_work_items) if (max_items <= 0) else min(len(need_work_items), max_items)
    gov_progress["total_videos"] = target_limit
    gov_progress["processed_videos"] = 0
    gov_progress["covers_extracted"] = 0
    gov_progress["nfos_generated"] = 0
    gov_progress["ai_batches_done"] = 0
    
    push_log(f"专区【{category_name}】全盘盘点完毕：共 {total_v} 部视频，待处理目标: {len(need_work_items)} 部 (待补封面: {missing_covers_count}, 待补 NFO: {missing_nfos_count}, 缺流信息: {missing_streams_count})")
    
    processed_count = 0
    
    start_gate = _StartGate(max(MIN_SAFE_DELAY, current_delay))
    cover_pool = ThreadPoolExecutor(max_workers=cover_workers, thread_name_prefix="cover")
    cover_futures = []
    try:
        for folder_path, items in sub_batches.items():
            if processed_count >= target_limit: break
            if gov_progress["is_paused_for_captcha"]: break
        
            sub_need_work = [it for it in items if not it.get("is_sub", False) and ((not it["has_nfo"]) or (extract_covers and not it["has_poster"]) or (probe_streams and not it["has_streamdetails"]))]
            if not sub_need_work:
                continue
            
            sub_folder_name = os.path.basename(folder_path) or category_name
            # AI 必须看到从 TreeStrms 根开始的完整目录层级，不能只看到当前末级目录名。
            # 例如：成人/舞蹈/精舞社/精舞社 可涵 第1期/4K竖版_11.strm
            output_root = os.path.abspath(cfg.get("default_output", "/Movies/TreeStrms"))
            folder_rel_path = os.path.relpath(folder_path, output_root)
            sample_files = [
                os.path.relpath(x["strm_path"], output_root)
                for x in items
            ]
        
            # 1. 智能 AI 审批
            needs_nfo = any(not it["has_nfo"] for it in items)
            ai_res = None
            current_ai_cfg = load_config().get("ai_governance", ai_cfg)
            if needs_nfo and current_ai_cfg.get("enabled") and current_ai_cfg.get("api_key"):
                ai_res = call_ai_auditor(folder_rel_path, sample_files, current_ai_cfg)
                if ai_res:
                    gov_progress["ai_batches_done"] += 1
                    push_log(f"🤖 [{sub_folder_name}] AI 审批就绪: 分类={ai_res.get('genres') or ai_res.get('genre')} 制作方={ai_res.get('studio')}")

            # 过滤本目录下真正需要处理的条目
            active_items = [it for it in items if not it.get("is_sub", False) and ((not it["has_nfo"]) or (extract_covers and not it["has_poster"]) or (probe_streams and not it["has_streamdetails"]))]
            if not active_items:
                continue

            # 2. 针对需要写 NFO 的条目，按批次（每批 30 个）让大模型精准提取文件名特异性元数据
            items_needing_nfo = [it for it in active_items if not it["has_nfo"]]
            file_ai_details = {}
            failed_ai_paths = set()
            ai_ctx = dir_context(ai_res)
            if items_needing_nfo and current_ai_cfg.get("enabled") and current_ai_cfg.get("api_key"):
                # 使用较稳定的配置批次；异常配置回退到 50，避免过大请求超时。
                try:
                    ai_batch_chunk = int(current_ai_cfg.get("batch_size", 50))
                except (TypeError, ValueError):
                    ai_batch_chunk = 50
                if ai_batch_chunk <= 0:
                    ai_batch_chunk = 50
                for i in range(0, len(items_needing_nfo), ai_batch_chunk):
                    batch_slice = items_needing_nfo[i:i + ai_batch_chunk]
                    # 将 相对路径（含各级子目录分类上下文）+ 文件名 一并提供给大模型
                    batch_items_payload = []
                    for x in batch_slice:
                        rel_to_root = os.path.relpath(x["strm_path"], output_root)
                        batch_items_payload.append(rel_to_root)
                    names_to_audit = [os.path.relpath(x["strm_path"], output_root) for x in batch_slice]
                    push_log(f"🧠 [{sub_folder_name}] 正在并发请求 AI 深度提炼完整路径 ({i+1}~{min(i+ai_batch_chunk, len(items_needing_nfo))}/{len(items_needing_nfo)})...")
                    chunk_res = call_ai_item_auditor(batch_items_payload, folder_rel_path, current_ai_cfg, failed_paths=failed_ai_paths, ctx=ai_ctx)
                    if chunk_res:
                        # 兼容返回 key 为 base_name 或者带路径的原始 payload
                        for k, v in chunk_res.items():
                            clean_k = k.split(" (路径层级:")[0].strip()
                            # 新格式返回完整路径；兼容旧模型仍返回带说明后缀的 key。
                            clean_k = clean_k.strip()
                            file_ai_details[clean_k] = v
                            file_ai_details[k] = v
                    resolved_paths = {p for p in names_to_audit if p in file_ai_details}
                    fallback_paths = [p for p in names_to_audit if p not in resolved_paths]
                    if fallback_paths:
                        fallback_res = call_ai_translation_fallback(fallback_paths, folder_rel_path, current_ai_cfg)
                        for k, v in fallback_res.items():
                            file_ai_details[k] = v
                    failed_ai_paths.update(p for p in names_to_audit if p not in file_ai_details)

            # 先顺序极速完成 NFO 补齐与元数据准备
            work_tasks = []
            used_titles = existing_titles(_nfo_title(x["nfo_path"]) for x in items if x["has_nfo"])
            cover_failures = _load_cover_failures()
            skipped_broken = 0
            for it in active_items:
                if processed_count >= target_limit or gov_progress["is_paused_for_captcha"]:
                    break
                processed_count += 1
                gov_progress["processed_videos"] = processed_count

                with open(it["strm_path"], "r", encoding="utf-8") as sf:
                    raw_target = sf.read().strip()
                    raw_target_decoded = unquote(raw_target)
                    video_name = os.path.basename(raw_target_decoded)

                # 1. 严格由 AI 大模型提炼生成 NFO（彻底移除死板规则兜底，防元数据污染）
                if not it["has_nfo"]:
                    # 优先注入大模型针对该单文件的个性化提炼结果
                    item_rel_path = os.path.relpath(it["strm_path"], output_root)
                    item_ai = (
                        file_ai_details.get(item_rel_path)
                        or file_ai_details.get(it["base_name"])
                        or file_ai_details.get(video_name)
                    )
                    if not item_ai or not isinstance(item_ai, dict):
                        # AI 失败只跳过 NFO（等补偿），封面照常进抽帧队列：封面不依赖 AI
                        push_log(f"⏭️ [跳过NFO] 【{video_name}】文件级 AI 未成功返回，保持 NFO 缺失，等待补偿（封面照常抽取）")
                    else:
                        clean_title = unique_title(item_ai.get("clean_title") or it["base_name"], it["base_name"], used_titles)
                        meta = assemble_meta(item_ai, ai_ctx, category_of(folder_rel_path), clean_title,
                                             failed=item_rel_path in failed_ai_paths)
                        write_nfo_file(it["nfo_path"], meta)
                        gov_progress["nfos_generated"] += 1
                        it["has_nfo"] = True
                        studio_tag = f"[{meta.get('studio')}]" if meta.get('studio') else ""
                        genre_tag = f"/{meta.get('genres', [''])[0]}" if meta.get('genres') else ""
                        push_log(f"📝 [生成NFO] 【{video_name}】元数据就绪 {studio_tag}/{genre_tag} (封面:{'已存在' if it['has_poster'] else '待抽取'}, 累计NFO: {gov_progress['nfos_generated']})")
                elif probe_streams and not has_streamdetails_in_nfo(it["nfo_path"]):
                    push_log(f"📋 [核验NFO] 【{video_name}】发现历史NFO存在但缺少音视频流，已加入深度补流队列！")

                # 2. 判定是否需要进入 CD2 探针 / 抽封面队列
                needs_poster = extract_covers and not it["has_poster"]
                needs_probe = probe_streams and not has_streamdetails_in_nfo(it["nfo_path"])
                if (needs_poster or needs_probe) and _is_known_broken(cover_failures, raw_target):
                    skipped_broken += 1
                    continue
                if needs_poster or needs_probe:
                    reason ="缺封面+缺流信息" if (needs_poster and needs_probe) else ("缺封面" if needs_poster else "有封面但缺流信息")
                    # AI 没写出 NFO 时不让抽帧去建空壳 NFO：空壳会被当成「已有 NFO」，以后的治理就再也不会补 AI 简介
                    nfo_for_probe = it["nfo_path"] if it["has_nfo"] else None
                    work_tasks.append((raw_target, it["poster_path"], it["thumb_path"], nfo_for_probe, video_name, needs_poster, reason))

            if skipped_broken:
                push_log(f"⏭️ [跳过损坏文件] 专区【{category_name}】{skipped_broken} 个文件近 {COVER_FAILURE_SKIP_DAYS} 天内已确认码流损坏，本轮不再读取（记录见 data/cover_failures.json，删除对应条目可强制重试）")

            # 3. CD2 本地通道多路并发 Fast Seek 抽封面 + 顺带探针流信息
            if work_tasks:
                def _extract_worker(task):
                    raw_t, p_path, th_path, nfo_p, v_name, do_poster, reason = task
                    if gov_progress["is_paused_for_captcha"]:
                        return
                    # 起读新文件全局限速（多路并发共用），读取 / 解码本身并行
                    start_gate.wait()
                    try:
                        if do_poster:
                            diagnostic = {}
                            cd2_root = cfg.get("cd2_mount_path", "/Movies/CloudDrive/115")
                            s_prefix = cfg.get("default_prefix", DEFAULT_STREAM_PREFIX)
                            # 单封面策略：只写 -poster.jpg，不生成 -thumb.jpg
                            ok = extract_cover_by_cd2(raw_t, p_path, None, nfo_path=nfo_p, diagnostic=diagnostic, cd2_mount_path=cd2_root, stream_prefix=s_prefix)
                            if ok:
                                _update_cover_failure(raw_t, None)
                                with gov_lock:
                                    gov_progress["covers_extracted"] += 1
                                    gov_progress["recent_success_streak"] += 1
                                    note = f"（{diagnostic['note']}）" if diagnostic.get("note") else ""
                                    push_log(f"📸 [补齐封面] 【{v_name}】({reason}) ➔ 成功提取居中黄金封面并注入4K/AAC/大小！{note}(已补封面: {gov_progress['covers_extracted']} 张)")
                            else:
                                detail = diagnostic.get("reason", "未知失败")
                                if diagnostic.get("detail"):
                                    detail += f"：{diagnostic['detail']}"
                                if diagnostic.get("probe_returncode") is not None:
                                    detail += f"；ffprobe返回码={diagnostic['probe_returncode']}"
                                if diagnostic.get("probe_stderr"):
                                    detail += f"；stderr={diagnostic['probe_stderr']}"
                                detail += f"；STRM目标={raw_t}；实际物理探测路径={diagnostic.get('mapped_path', '未转换')}"
                                if diagnostic.get("permanent"):
                                    _update_cover_failure(raw_t, {"name": v_name, "reason": diagnostic.get("reason", ""), "ts": time.time()})
                                    detail += f"；已记入损坏清单，{COVER_FAILURE_SKIP_DAYS} 天内不再重试"
                                push_log(f"⚠️ [补齐封面失败] 【{v_name}】({reason}) ➔ {detail[:2200]}")
                        else:
                            # 封面已有，仅需深度探针补充音视频流信息与大小
                            cd2_root = cfg.get("cd2_mount_path", "/Movies/CloudDrive/115")
                            s_prefix = cfg.get("default_prefix", DEFAULT_STREAM_PREFIX)
                            p_diag = {}
                            host_target = resolve_cd2_path(map_to_cd2_path(raw_t, cd2_root, s_prefix), p_diag)
                            if not host_target:
                                push_log(f"⚠️ [补流失败] 【{v_name}】➔ {p_diag.get('reason')}：{p_diag.get('detail', '')}；实际物理探测路径={p_diag.get('mapped_path')}")
                                return
                            m_info = probe_media_info(host_target, timeout_sec=35)
                            if update_nfo_with_streamdetails(nfo_p, m_info):
                                with gov_lock:
                                    gov_progress["recent_success_streak"] += 1
                                    v_str = f"{m_info.get('video', {}).get('width')}x{m_info.get('video', {}).get('height')}"
                                    a_str = f"{m_info.get('audio', {}).get('codec', 'audio')} {m_info.get('audio', {}).get('channels', 2)}ch"
                                    size_mb = round(m_info.get('filesize', 0) / (1024 * 1024), 1)
                                    push_log(f"🔍 [深度补流] 【{v_name}】➔ 成功补全流信息与大小: {v_str}, {a_str}, 大小:{size_mb}MB, 时长:{round(m_info.get('duration', 0))}s")
                            else:
                                push_log(f"⚠️ [探针重试中] 【{v_name}】CD2响应延迟或超时，保留原NFO绝不污染，留待后续复读")
                    except Exception as exc:
                        push_log(f"⚠️ [治理条目异常] 【{v_name}】({reason}) ➔ {type(exc).__name__}: {str(exc)[:500]}")

                # 115 流控红线：起读新文件全局按 start_gate 间隔；cover_threads 路并行读取 / 解码
                for task in work_tasks:
                    cover_futures.append(cover_pool.submit(_extract_worker, task))
                # 积压过多时先等一等，避免 AI/NFO 阶段远远跑在抽帧前面
                cover_futures = [f for f in cover_futures if not f.done()]
                while len(cover_futures) > cover_workers * 8:
                    wait(cover_futures, return_when=FIRST_COMPLETED)
                    cover_futures = [f for f in cover_futures if not f.done()]
                    
    finally:
        # 等已提交的抽帧全部结束再收尾，完成日志与缓存刷新反映真实结果
        cover_pool.shutdown(wait=True)

    gov_progress["elapsed"] = round(time.time() - start_t, 2)
    done_msg = f"🎉 专区【{category_name}】CD2 无风控治理圆满完成！共补齐 NFO: {gov_progress['nfos_generated']} 个，补齐封面: {gov_progress['covers_extracted']} 张！耗时: {gov_progress['elapsed']}秒"
    push_log(done_msg)
    send_telegram_alert(f"✅ [TreeSTRM 完成通知]\n{done_msg}")
    
    refresh_category_cache(category_name)
    refresh_emby_after_job(category_name)
    current_running_job = None


_category_cache_lock = threading.Lock()

def refresh_category_cache(category_name: str):
    """动态更新全量底账缓存中该分类的真实物理统计，保证 UI 刷新立即可见"""
    try:
        from engine.scanner import scan_single_category
        cfg = load_config()
        cache_file = os.path.join(DATA_DIR, "categories_cache.json")
        cat_dir = os.path.join(cfg.get("default_output", "/Movies/TreeStrms"), "成人", category_name)
        fresh_stat = scan_single_category(cat_dir)

        with _category_cache_lock:
            c_map = {}
            if os.path.exists(cache_file):
                try:
                    with open(cache_file, "r", encoding="utf-8") as cf:
                        c_map = json.load(cf)
                except Exception:
                    pass
            c_map[category_name] = fresh_stat
            tmp_file = cache_file + ".tmp"
            with open(tmp_file, "w", encoding="utf-8") as cf:
                json.dump(c_map, cf, ensure_ascii=False, indent=2)
            os.replace(tmp_file, cache_file)
    except Exception as e:
        push_log(f"⚠️ 更新专区底账缓存异常: {e}")

def refresh_emby_after_job(category_name: str):
    try:
        if load_config().get("auto_refresh_after_governance", False):
            from services.emby_client import EmbyClient
            EmbyClient().trigger_category_refresh(category_name)
        else:
            push_log(f"⏸️ 专区【{category_name}】元数据已更新，按配置暂不自动刷新 Emby")
    except Exception:
        pass

def _restore_queue():
    restored = _load_queue_state()
    if not restored:
        return
    with gov_lock:
        known = {q.get("category") for q in governance_queue}
        governance_queue[:0] = [j for j in restored if j.get("category") not in known]
        gov_progress["queue_length"] = len(governance_queue)
    push_log(f"♻️ 已恢复重启前的专区治理队列 {len(restored)} 个：{'、'.join(j.get('category', '') for j in restored)}")


def queue_worker_loop():
    # 线程在模块导入中途就启动：等 is_category_locked 等后续定义就绪再恢复队列，避免取出任务后 NameError 丢任务
    for _ in range(300):
        if "is_category_locked" in globals():
            break
        time.sleep(0.1)
    try:
        _restore_queue()
    except Exception as e:
        push_log(f"⚠️ 恢复治理队列失败: {str(e)[:80]}")
    while True:
        try:
            if governance_queue and not current_running_job and not gov_progress["is_paused_for_captcha"]:
                with gov_lock:
                    next_job = governance_queue.pop(0)
                    gov_progress["queue_length"] = len(governance_queue)
                # 加锁专区与免打扰专区（如：有声小说内嵌ID3标签）绝不触碰；排队后才加锁的也在这里拦下
                if is_category_locked(next_job.get("category", "")):
                    push_log(f"🛡️ 专区【{next_job.get('category')}】不参与专区治理，自动跳过！")
                    _save_queue_state()
                    continue
                _save_queue_state(running=next_job)
                process_single_category_job(next_job)
                _save_queue_state()
            else:
                if not current_running_job and not gov_progress["is_paused_for_captcha"]:
                    gov_progress["is_running"] = False
                    gov_progress["stage"] = "就绪"
                    gov_progress["category"] = ""
                time.sleep(1)
        except Exception as e:
            push_log(f"⚠️ 队列调度异常: {str(e)[:50]}")
            time.sleep(2)

threading.Thread(target=queue_worker_loop, daemon=True).start()

# ----------------- 单独清理文件夹内失效元数据核心 -----------------

from engine.cleaner import clean_orphan_metadata_for_category

# 永久免打扰专区（如有声小说内嵌 ID3 标签），无论配置如何都不治理
NO_TOUCH_CATEGORIES = {"有声小说"}


def governance_excluded() -> set:
    """不参与专区治理的专区（config.governance_excluded）：官方刮削或自有元数据的专区（番号/FC2/欧美/AI短剧…）。
    不做抽帧封面、AI NFO、孤立清理和 NFO 重写，也不在「专区治理」里列出；STRM 同步与官方刮削不受影响。"""
    return set(load_config().get("governance_excluded") or []) | NO_TOUCH_CATEGORIES


def is_category_locked(category: str) -> bool:
    return category in governance_excluded()


def _excluded_msg(category: str, what: str) -> str:
    return f"专区【{category}】不参与专区治理（官方刮削/自有元数据），不做{what}"


# ----------------- FastAPI Web 服务 -----------------

app = FastAPI(title="TreeSTRM 目录树监控控制台", version="2.2.0")

# ----------------- 访问口令鉴权 -----------------
# /api/* 会返回 115 Cookie、AI api_key 等凭据且服务监听 0.0.0.0，必须鉴权。
# 口令优先级：环境变量 > config.json 的 access_token > 首次启动自动生成并写回 config.json
ACCESS_TOKEN_ENV = "TREESTRM_ACCESS_TOKEN"
ACCESS_TOKEN_HEADER = "X-Access-Token"

def ensure_access_token() -> str:
    env_token = os.environ.get(ACCESS_TOKEN_ENV, "").strip()
    if env_token:
        return env_token
    token = str(load_config().get("access_token") or "").strip()
    if not token:
        token = secrets.token_urlsafe(24)
        modify_config(lambda cfg: cfg.update(access_token=token))
        print(f"[TreeSTRM] 已自动生成访问口令并写入 {CONFIG_FILE} 的 access_token 字段: {token}", flush=True)
    return token

ACCESS_TOKEN = ensure_access_token()

def public_config(cfg: dict) -> dict:
    """返回给前端的配置不回显访问口令本身"""
    return {k: v for k, v in cfg.items() if k != "access_token"}

@app.middleware("http")
async def require_access_token(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        supplied = request.headers.get(ACCESS_TOKEN_HEADER, "")
        if not hmac.compare_digest(supplied.encode("utf-8"), ACCESS_TOKEN.encode("utf-8")):
            return JSONResponse(status_code=401, content={"detail": "访问口令错误或缺失"})
    return await call_next(request)

# ----------------- 官方刮削模块 -----------------
from scraper import ScraperService
from scraper.api import build_router as build_scraper_router

def _on_scrape_category_done(category_name: str, stats: dict):
    refresh_category_cache(category_name)
    refresh_emby_after_job(category_name)

scraper_svc = ScraperService(data_dir=DATA_DIR, load_config=load_config, log=push_log, on_category_done=_on_scrape_category_done)
scraper_svc.start()
app.include_router(build_scraper_router(lambda: scraper_svc, modify_config))

sync_lock = threading.Lock()

def do_sync_task(rule_ids: Optional[List[str]] = None):
    with sync_lock:
        sync_progress["is_syncing"] = True
        try:
            _run_sync_rules(rule_ids)
        finally:
            # 任何异常都必须复位，否则 is_syncing 永久为 True，后续所有同步请求都会被拒绝
            sync_progress["is_syncing"] = False
            sync_progress["stage"] = "就绪"

def _update_sync_progress(processed: int, total: int, created: int, skipped: int, deleted: int):
    sync_progress.update(processed=processed, total=total, created=created, skipped=skipped, deleted=deleted)

def _run_sync_rules(rule_ids: Optional[List[str]]):
    push_log("======== 开始执行目录树 STRM 全量对账同步 ========")
    cfg = load_config()
    cookie = cfg.get("cookie")
    if not cookie:
        push_log("❌ 错误：115 Cookie 为空，请先在下方保存 Cookie！")
        return
        
    rules = cfg.get("rules", [])
    layer_limit = int(cfg.get("layer_limit") or 25)
    rule_updates: Dict[str, dict] = {}

    for r in rules:
        if not r.get("enabled", True): continue
        if rule_ids and r.get("id") not in rule_ids: continue
        
        start_t = time.time()
        r_name = r.get("name")
        cid = r.get("cid", "0")
        out_dir = r.get("output_dir") or cfg.get("default_output")
        prefix = r.get("prefix") or cfg.get("default_prefix")
        sync_subs = r.get("sync_subtitles", True)
        auto_clean = r.get("auto_cleanup_orphan", True)
        
        sync_progress["rule_name"] = r_name
        sync_progress["stage"] = f"正在同步【{r_name}】"
        push_log(f"▶ 正在处理规则【{r_name}】(CID: {cid}) ➔ 落地: {out_dir}")
        
        try:
            tree_text = export_115_tree(cookie, cid=cid, layer_limit=layer_limit)
            videos, subs, ext_stats = parse_tree_1to1(tree_text, target_dir_name=r_name, include_subs=sync_subs,
                                                         audio_categories=set(cfg.get("audio_categories") or []))
            vc, vs, vd = sync_strms_pure_1to1(
                videos, subs, out_dir, prefix,
                auto_cleanup=auto_clean,
                progress_callback=_update_sync_progress,
                scope=r_name,
            )
            elapsed = round(time.time() - start_t, 2)
            
            rule_updates[r.get("id")] = {
                "last_sync": time.strftime("%Y-%m-%d %H:%M:%S"),
                "last_status": f"成功 (新增 +{vc}, 跳过 {vs}, 清理过期 -{vd})",
                "video_count": len(videos),
                "sub_count": len(subs),
                "ext_stats": ext_stats,
            }
            
            append_history({
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "rule_name": r_name,
                "status": "success",
                "total_videos": len(videos),
                "total_subs": len(subs),
                "created": vc,
                "skipped": vs,
                "deleted": vd,
                "elapsed_sec": elapsed,
                "output_dir": out_dir,
                "prefix": prefix,
                "ext_stats": ext_stats
            })
        except Exception as e:
            rule_updates[r.get("id")] = {
                "last_sync": time.strftime("%Y-%m-%d %H:%M:%S"),
                "last_status": f"失败: {str(e)}",
            }
            push_log(f"❌ 规则【{r_name}】执行失败: {str(e)}")
            append_history({
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "rule_name": r_name,
                "status": "error",
                "message": str(e)
            })
        
        time.sleep(2)

    def _apply_rule_updates(fresh: dict):
        for rule in fresh.get("rules", []):
            if rule.get("id") in rule_updates:
                rule.update(rule_updates[rule.get("id")])
    modify_config(_apply_rule_updates)
    push_log("======== 全部全量任务执行完毕 ========")

@app.get("/api/config")
def get_config():
    return public_config(load_config())

@app.post("/api/config")
def update_config(data: ConfigModel):
    def _apply(cfg: dict):
        cfg["cookie"] = data.cookie
        cfg["default_prefix"] = data.default_prefix
        cfg["cd2_mount_path"] = data.cd2_mount_path or DEFAULT_CD2_MOUNT_PATH
        cfg["default_output"] = data.default_output
        cfg["layer_limit"] = data.layer_limit
        cfg["sync_subtitles"] = data.sync_subtitles
        cfg["auto_cleanup_orphan"] = data.auto_cleanup_orphan
        cfg["cover_threads"] = data.cover_threads
        ai_cfg = dict(cfg.get("ai_governance") or {})
        ai_cfg.update(data.ai_governance.dict())
        cfg["ai_governance"] = ai_cfg
        cfg["auto_sync_enabled"] = data.auto_sync_enabled
        cfg["auto_sync_interval_mins"] = max(5, int(data.auto_sync_interval_mins))
        for key in ("tpdb_base", "tpdb_token", "telegram_bot_token", "telegram_chat_id"):
            value = getattr(data, key)
            if value is not None:
                cfg[key] = value.strip()
    cfg = modify_config(_apply)
    return {"status": "ok", "config": public_config(cfg)}

# ----------------- 动态热调速 API -----------------

@app.get("/api/speed")
def get_speed():
    return {"delay": get_dynamic_delay()}

@app.post("/api/speed")
def set_speed(delay: float):
    safe_delay = max(MIN_SAFE_DELAY, float(delay))
    with open(SPEED_FILE, "w") as f:
        json.dump({"delay": safe_delay}, f)
    push_log(f"⚡ [流控调速生效] 抽帧延时已切换为: {safe_delay}s，后台流水线即时以该速度推进！")
    return {"status": "ok", "delay": safe_delay}

# ----------------- 二级专区 API -----------------


CATEGORIES_CACHE_FILE = os.path.join(DATA_DIR, "categories_cache.json")

def load_categories_cache(root_dir: str) -> Dict[str, dict]:
    """读取专区底账缓存；缓存缺失或损坏时触发一次并发物理盘点并回写"""
    if os.path.exists(CATEGORIES_CACHE_FILE):
        try:
            with open(CATEGORIES_CACHE_FILE, "r", encoding="utf-8") as cf:
                data = json.load(cf)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    from engine.scanner import sync_cache_to_disk
    return sync_cache_to_disk(CATEGORIES_CACHE_FILE, root_dir)

@app.get("/api/tasks")
def get_primary_tasks():
    cfg = load_config()
    rules = cfg.get("rules", [])
    res = []
    
    root_dir = os.path.join(cfg.get("default_output", "/Movies/TreeStrms"), "成人")
    sub_categories_count = 0
    if os.path.exists(root_dir):
        sub_categories_count = sum(1 for d in os.listdir(root_dir) if os.path.isdir(os.path.join(root_dir, d)))
    # 读取专区底账缓存，避免每次请求 os.walk 十几万文件；缓存不存在时盘点一次并落盘
    cached_map = load_categories_cache(root_dir)
    total_videos = sum(x.get("video_count", 0) for x in cached_map.values())
    total_subs = sum(x.get("sub_count", 0) for x in cached_map.values())
    total_covers = sum(x.get("cover_count", 0) for x in cached_map.values())
    total_nfos = sum(x.get("nfo_count", 0) for x in cached_map.values())

    cover_pct = round(total_covers / total_videos * 100) if total_videos > 0 else 100
    nfo_pct = round(total_nfos / total_videos * 100) if total_videos > 0 else 100
    
    res.append({
        "id": "chengren",
        "name": "成人",
        "description": f"{sub_categories_count} 个专属分类子专区 · 涵盖 3D动漫、FC2、欧美大厂、无码女优、女团与车模等",
        "badge": "核心媒体库",
        "path": root_dir,
        "cid": next((r.get("cid") for r in rules if r.get("name") == "成人"), DEFAULT_ADULT_CID),
        "sub_categories_count": sub_categories_count,
        "video_count": total_videos,
        "sub_count": total_subs,
        "cover_count": total_covers,
        "nfo_count": total_nfos,
        "cover_pct": cover_pct,
        "nfo_pct": nfo_pct,
        "last_sync": rules[0].get("last_sync", "实时") if rules else "实时",
        "status": "就绪",
        "status_color": "emerald"
    })
    
    res.append({
        "id": "movies_and_tv",
        "name": "影视剧集 & 动漫",
        "description": "电影、4K蓝光原盘、电视剧、短剧、国漫日漫等主流正剧库",
        "badge": "规划拓展中",
        "path": os.path.join(cfg.get("default_output", DEFAULT_OUTPUT_DIR), "影视"),
        "cid": DEFAULT_MOVIES_CID,
        "sub_categories_count": 0,
        "video_count": 0,
        "sub_count": 0,
        "cover_count": 0,
        "nfo_count": 0,
        "cover_pct": 0,
        "nfo_pct": 0,
        "last_sync": "待接入",
        "status": "模块待接入",
        "status_color": "slate"
    })
    
    return res

@app.post("/api/categories/scrape_official")
def trigger_official_scrape(category: str, max_items: int = 0, overwrite: Optional[str] = None, retry_failed: bool = False):
    """兼容旧入口：转交刮削模块排队执行"""
    from scraper.runner import PathError
    try:
        job_id = scraper_svc.enqueue(category, {"max_items": max_items, "overwrite": overwrite, "retry_failed": retry_failed})
    except PathError as exc:
        return {"status": "error", "message": str(exc)}
    return {"status": "queued", "job_id": job_id, "message": f"专区【{category}】已加入官方刮削队列"}



@app.get("/api/rules")
def get_rules_api():
    """
    通用对账任务管理列表：动态读取 config.json 中的所有 rules
    """
    cfg = load_config()
    rules = cfg.get("rules", [])
    output_base = cfg.get("default_output", "/Movies/TreeStrms")
    
    result = []
    for r in rules:
        r_name = r.get("name", "未命名任务")
        r_id = r.get("id", r_name)
        r_cid = r.get("cid", "")
        # STRM 落地路径为 <规则输出目录>/<规则名>/...（目录树相对路径以规则名开头）
        r_dir = os.path.join(r.get("output_dir") or output_base, r_name)
        # 专区底账缓存只覆盖 <default_output>/成人，其它规则不能复用，否则所有卡片都显示成人库的数字
        uses_category_cache = os.path.abspath(r_dir) == os.path.abspath(os.path.join(output_base, "成人"))
        
        # 统计该对账任务目录下的实际文件与子专区数
        v_count = 0
        c_count = 0
        n_count = 0
        sub_count = 0
        subdirs_list = []
        
        # 1. 优先读取秒级全量底账缓存（0.001秒极速返回，杜绝19万文件IO卡死）
        cache_file = os.path.join(DATA_DIR, "categories_cache.json")
        cached_map = {}
        if os.path.exists(cache_file):
            try:
                with open(cache_file, "r", encoding="utf-8") as cf:
                    cached_map = json.load(cf)
            except Exception:
                pass

        if cached_map and uses_category_cache:
            subdirs_list = sorted(list(cached_map.keys()))
            v_count = sum(x.get("video_count", 0) for x in cached_map.values())
            c_count = sum(x.get("cover_count", 0) for x in cached_map.values())
            n_count = sum(x.get("nfo_count", 0) for x in cached_map.values())
            sub_count = sum(x.get("sub_count", 0) for x in cached_map.values())
            if gov_progress.get("is_running"):
                live_nfos = gov_progress.get("nfos_generated", 0)
                live_covers = gov_progress.get("covers_extracted", 0)
                n_count += live_nfos
                c_count += live_covers
        elif os.path.exists(r_dir):
            subdirs = sorted([d for d in os.listdir(r_dir) if os.path.isdir(os.path.join(r_dir, d))])
            subdirs_list = subdirs
            v_set = set()
            c_set = set()
            n_set = set()
            from core.fast_fs import fast_walk_files
            dir_files_map = fast_walk_files(r_dir)
            for root, files in dir_files_map.items():
                for f in files:
                    if f.endswith('.strm'):
                        m = re.search(r'\(([^)]+)\)\.strm$', f)
                        ext = ('.' + m.group(1).lower()) if m else ''
                        if ext in COMPREHENSIVE_SUBTITLE_EXTS:
                            sub_count += 1
                        else:
                            v_set.add(os.path.join(root, f[:-5]))
                    elif f.endswith('-poster.jpg') or f.endswith('-poster.png') or f.endswith('-poster.jpeg') or f.endswith('-poster.webp') or f.endswith('-poster.gif'):
                        m_base = re.sub(r'-poster\.(jpg|png|jpeg|webp|gif)$', '', f, flags=re.IGNORECASE)
                        c_set.add(os.path.join(root, m_base))
                    elif f.endswith('.nfo'):
                        n_set.add(os.path.join(root, f[:-4]))
            v_count = len(v_set)
            c_count = len(c_set.intersection(v_set))
            n_count = len(n_set.intersection(v_set))
                        
        c_pct = round(c_count / v_count * 100) if v_count > 0 else 100
        n_pct = round(n_count / v_count * 100) if v_count > 0 else 100
        
        result.append({
            "id": r_id,
            "name": r_name,
            "cid": r_cid,
            "prefix": r.get("prefix", DEFAULT_STREAM_PREFIX),
            "output_dir": r.get("output_dir", output_base),
            "enabled": r.get("enabled", True),
            "last_sync": r.get("last_sync", "未同步"),
            "last_status": r.get("last_status", "就绪"),
            "video_count": v_count if v_count > 0 else r.get("video_count", 0),
            "sub_count": sub_count if sub_count > 0 else r.get("sub_count", 0),
            "cover_count": c_count,
            "nfo_count": n_count,
            "cover_pct": c_pct,
            "nfo_pct": n_pct,
            "sub_categories_count": len(subdirs_list),
            # 专区治理（/api/categories）目前只支持 <default_output>/成人
            "governable": uses_category_cache
        })
    return result

@app.post("/api/rules/add")
def add_rule_api(payload: dict):
    name = str(payload.get("name") or "").strip()
    cid = str(payload.get("cid") or "").strip()
    if not name or not cid:
        raise HTTPException(status_code=400, detail="任务名称与 115 目录 CID 不能为空！")
    created: Dict[str, dict] = {}

    def _apply(cfg: dict):
        rules = cfg.setdefault("rules", [])
        for r in rules:
            if r.get("name") == name or r.get("cid") == cid:
                raise HTTPException(status_code=400, detail=f"已存在同名或同 CID 任务：{name}")
        created["rule"] = {
            "id": f"rule_{int(time.time() * 1000)}",
            "name": name,
            "cid": cid,
            "output_dir": str(payload.get("output_dir") or "").strip() or cfg.get("default_output", DEFAULT_OUTPUT_DIR),
            "prefix": str(payload.get("prefix") or "").strip() or cfg.get("default_prefix", DEFAULT_STREAM_PREFIX),
            "sync_subtitles": True,
            "auto_cleanup_orphan": True,
            "enabled": True,
            "last_sync": "刚刚创建",
            "last_status": "就绪",
            "video_count": 0,
            "sub_count": 0
        }
        rules.append(created["rule"])

    modify_config(_apply)
    push_log(f"➕ 新增通用对账任务【{name}】(CID: {cid}) 成功！")
    return {"status": "ok", "rule": created["rule"]}

@app.delete("/api/rules/{rule_id}")
def delete_rule_api(rule_id: str):
    modify_config(lambda cfg: cfg.update(rules=[r for r in cfg.get("rules", []) if r.get("id") != rule_id and r.get("name") != rule_id]))
    push_log(f"🗑️ 已删除对账任务: {rule_id}")
    return {"status": "ok"}

@app.get("/api/categories")
def get_categories(refresh: bool = False):
    cfg = load_config()
    root_dir = os.path.join(cfg.get("default_output", "/Movies/TreeStrms"), "成人")
    excluded = governance_excluded()

    if not os.path.exists(root_dir):
        return []

    res = []
    subdirs = sorted([d for d in os.listdir(root_dir) if os.path.isdir(os.path.join(root_dir, d)) and d not in excluded])
    
    running_cat = current_running_job.get("category") if current_running_job else None
    queued_cats = [q.get("category") for q in governance_queue]
    
    cache_file = os.path.join(DATA_DIR, "categories_cache.json")
    cached_map = {}

    # 若请求强制刷新或缓存文件不存在，直接触发极速物理盘点并回写缓存
    if refresh or not os.path.exists(cache_file):
        try:
            from engine.scanner import sync_cache_to_disk
            cached_map = sync_cache_to_disk(cache_file, root_dir)
            push_log("🔄 [底账校准] 已完成全盘极速物理盘点，专区底账已 100% 刷新对齐！")
        except Exception as e:
            push_log(f"⚠️ 物理盘点失败: {e}")

    if not cached_map and os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as cf:
                cached_map = json.load(cf)
        except Exception:
            pass

    for d in subdirs:
        p = os.path.join(root_dir, d)
        if d in cached_map:
            item = cached_map[d].copy()
            v_count = item.get("video_count", 0)
            sub_count = item.get("sub_count", 0)
            c_count = item.get("cover_count", 0)
            n_count = item.get("nfo_count", 0)
        else:
            sub_count = 0
            v_set = set()
            c_set = set()
            n_set = set()
            from core.fast_fs import fast_walk_files
            dir_files_map = fast_walk_files(p)
            for root, files in dir_files_map.items():
                for f in files:
                    if f.endswith('.strm'):
                        v_set.add(os.path.join(root, f[:-5]))
                    elif re.search(r'-(poster|thumb)\.(jpg|png|jpeg|webp|gif)$', f, re.IGNORECASE):
                        m_base = re.sub(r'-(poster|thumb)\.(jpg|png|jpeg|webp|gif)$', '', f, flags=re.IGNORECASE)
                        c_set.add(os.path.join(root, m_base))
                    elif f.endswith('.nfo'):
                        n_set.add(os.path.join(root, f[:-4]))
                    elif any(f.endswith(ext) for ext in COMPREHENSIVE_SUBTITLE_EXTS):
                        sub_count += 1
            v_count = len(v_set)
            c_count = len(c_set.intersection(v_set))
            n_count = len(n_set.intersection(v_set))
                
        is_scraped = False  # 加锁已取消：不治理的专区直接不列出
        status_state = "idle"
        status_text = "原生待治理"
        
        # 动态融合当前治理任务实时计数
        if d == running_cat:
            status_state = "running"
            status_text = "正在查漏补缺中..."
            if gov_progress.get("is_running"):
                live_nfos = gov_progress.get("nfos_generated", 0)
                live_covers = gov_progress.get("covers_extracted", 0)
                n_count = max(n_count, live_nfos)
                c_count = min(v_count, c_count + live_covers)
        elif d in queued_cats:
            pos = queued_cats.index(d) + 1
            status_state = "queued"
            status_text = f"已加入排队 (第 {pos} 位)"
            
        res.append({
            "name": d,
            "path": p,
            "video_count": v_count,
            "sub_count": sub_count,
            "cover_count": c_count,
            "nfo_count": n_count,
            "is_scraped": is_scraped,
            "type_desc": status_text,
            "status_state": status_state
        })
    return res

@app.get("/api/categories/names")
def get_category_names():
    """全部专区名（官方刮削页选专区用），以及不参与专区治理的专区。"""
    root_dir = os.path.join(load_config().get("default_output", "/Movies/TreeStrms"), "成人")
    names = sorted(d for d in os.listdir(root_dir) if os.path.isdir(os.path.join(root_dir, d))) if os.path.isdir(root_dir) else []
    excluded = governance_excluded()
    return {"all": names, "excluded": [d for d in names if d in excluded]}

@app.post("/api/categories/clean_orphan")
def trigger_clean_orphan(category: str):
    if is_category_locked(category):
        # 刮削/剧集类专区的 NFO、海报常与 STRM 不同名（tvshow.nfo、番号-C.strm 等），按同名判孤立会误删
        return {"status": "locked", "message": _excluded_msg(category, "孤立元数据清理"), "result": {}}
    res = clean_orphan_metadata_for_category(category)
    return {"status": "ok", "result": res}

@app.post("/api/categories/governance")
def trigger_category_governance(category: str, extract_covers: bool = True, probe_streams: bool = False, max_items: int = 0):
    if is_category_locked(category):
        return {"status": "locked", "message": _excluded_msg(category, " AI 治理与抽帧")}
    if current_running_job and current_running_job.get("category") == category:
        return {"status": "running", "message": f"专区【{category}】当前正在查漏补缺推进中！"}
        
    for q in governance_queue:
        if q.get("category") == category:
            return {"status": "already_queued", "message": f"专区【{category}】已在排队队列中，请耐心等待自动执行！"}
            
    with gov_lock:
        governance_queue.append({
            "category": category,
            "extract_covers": extract_covers,
            "probe_streams": probe_streams,
            "max_items": max_items
        })
        gov_progress["queue_length"] = len(governance_queue)
    _save_queue_state(running=current_running_job)

    if not current_running_job:
        push_log(f"📥 专区【{category}】已提交，立即启动 CD2 治理执行！")
        return {"status": "started", "message": f"专区【{category}】立即启动 CD2 治理执行！"}
    else:
        pos = len(governance_queue)
        push_log(f"📥 专区【{category}】已加入自动排队序列 (排在第 {pos} 位)！")
        return {"status": "queued", "message": f"已将【{category}】加入排队序列 (第 {pos} 位)！当前专区完成后将自动无缝接力推进！"}

@app.delete("/api/categories/governance/queue/{category}")
def remove_category_from_queue(category: str):
    global governance_queue
    with gov_lock:
        original_len = len(governance_queue)
        governance_queue = [q for q in governance_queue if q.get("category") != category]
        gov_progress["queue_length"] = len(governance_queue)
        if len(governance_queue) < original_len:
            _save_queue_state(running=current_running_job)
            push_log(f"🗑️ 已成功从排队序列中移除专区【{category}】")
            return {"status": "success", "message": f"已成功从排队序列中移除【{category}】！"}
        return {"status": "not_found", "message": f"专区【{category}】不在排队序列中"}

ai_repair_progress = {"is_running": False, "category": "", "categories": [], "found": 0, "repaired": 0, "failed": 0, "ledger_marked": 0}
ai_repair_lock = threading.Lock()


def _run_ai_repair(categories: List[str], limit: int):
    """重新请求 AI 修复「AI待补」兜底 NFO；只调用 AI 接口，不读 115，不影响治理队列。"""
    try:
        cfg = load_config()
        output_root = cfg.get("default_output", "/Movies/TreeStrms")
        totals = {"found": 0, "repaired": 0, "failed": 0, "ledger_marked": 0}
        for cat in categories:
            cat_dir = os.path.join(output_root, "成人", cat)
            if not os.path.isdir(cat_dir):
                push_log(f"⚠️ [AI待补修复] 专区不存在，跳过: {cat}")
                continue
            ai_repair_progress["category"] = cat
            nfos = find_pending_nfos(cat_dir)
            if limit > 0:
                nfos = nfos[:max(0, limit - totals["found"])]
            if not nfos:
                continue
            push_log(f"🩹 [AI待补修复] 专区【{cat}】发现 {len(nfos)} 个降级 NFO，开始重新请求 AI...")
            ai_cfg = load_config().get("ai_governance", {})
            if not (ai_cfg.get("enabled") and ai_cfg.get("api_key")):
                push_log("❌ [AI待补修复] AI 治理未启用或缺少 api_key，中止")
                break

            def ai_call(rels: List[str], folder_rel: str) -> Dict[str, dict]:
                return call_ai_item_auditor(rels, folder_rel, load_config().get("ai_governance", ai_cfg))

            base = dict(totals)

            def on_progress(st: dict):
                ai_repair_progress.update({k: base[k] + st[k] for k in ("found", "repaired", "failed")})

            try:
                batch_size = int(ai_cfg.get("batch_size", 40))
            except (TypeError, ValueError):
                batch_size = 40
            stats = repair_pending_nfos(nfos, output_root, ai_call, batch_size=batch_size, log=push_log, progress=on_progress)
            marked = mark_ledger_repaired(AI_FAILURE_LEDGER_FILE, set(stats["repaired_paths"]))
            for k in ("found", "repaired", "failed"):
                totals[k] += stats[k]
            totals["ledger_marked"] += marked
            ai_repair_progress.update(totals)
            push_log(f"✅ [AI待补修复] 专区【{cat}】完成：修复 {stats['repaired']} / {stats['found']}，仍失败 {stats['failed']}，台账结案 {marked} 批")
            if limit > 0 and totals["found"] >= limit:
                break
        push_log(f"🎉 [AI待补修复] 全部完成：修复 {totals['repaired']} / {totals['found']}，仍失败 {totals['failed']}")
    except Exception as e:
        push_log(f"❌ [AI待补修复] 异常中止: {type(e).__name__}: {e}")
    finally:
        ai_repair_progress["is_running"] = False
        ai_repair_progress["category"] = ""


@app.post("/api/ai/repair_nfo")
def trigger_ai_repair(category: str = "", limit: int = 0):
    """修复 AI 失败后降级生成的 NFO。category 为空表示全部专区，可用逗号分隔多个。"""
    root = os.path.join(load_config().get("default_output", "/Movies/TreeStrms"), "成人")
    with ai_repair_lock:
        if ai_repair_progress["is_running"]:
            return {"status": "busy", "message": "AI 待补修复正在进行中", "progress": ai_repair_progress}
        if category.strip():
            cats = [c.strip() for c in category.split(",") if c.strip()]
        else:
            cats = sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)))
        ai_repair_progress.update({"is_running": True, "category": "", "categories": cats, "found": 0, "repaired": 0, "failed": 0, "ledger_marked": 0})
    threading.Thread(target=_run_ai_repair, args=(cats, max(0, int(limit or 0))), daemon=True).start()
    return {"status": "started", "message": f"AI 待补修复已在后台启动（{len(cats)} 个专区）"}


# ----------------- 用当前提示词批量重写旧 NFO -----------------
ai_regen_progress = {"is_running": False, "cancelling": False, "category": "", "categories": [], "folders_total": 0,
                     "folders_done": 0, "nfos_total": 0, "ai_items": 0, "done": 0, "failed": 0, "skipped_dirs": 0}
ai_regen_lock = threading.Lock()
# 刮削库的 NFO 来自 mdc/官方源，不参与重写
REGEN_WRITE_WORKERS = 16
REGEN_BATCH_SIZE = 15  # 推理模型单批约 45s；小批 + 并发比大批串行快且不易超时
REGEN_EXCLUDE = {"AV女优", "无码刮削", "欧美刮削", "欧美刮削_01", "FC2", "我爱的AV", "AdultMovie", "有声小说"}


def _regen_item_call(get_cfg):
    def call(rels: List[str], folder_rel: str, ctx: dict) -> Dict[str, dict]:
        if ai_regen_progress["cancelling"]:
            return {}
        res = call_ai_item_auditor(rels, folder_rel, get_cfg(), ctx=ctx)
        missing = [r for r in rels if r not in res]
        if missing:
            res.update(call_ai_translation_fallback(missing, folder_rel, get_cfg()))
        with ai_regen_lock:
            ai_regen_progress["ai_items"] += len(res)
        return res
    return call


def _run_ai_regen(categories: List[str], folder_filter: str, limit: int, workers: int, model: str = ""):
    from concurrent.futures import ThreadPoolExecutor, as_completed
    try:
        cfg = load_config()
        output_root = cfg.get("default_output", "/Movies/TreeStrms")
        ai_cfg = cfg.get("ai_governance", {})
        ai_cfg = {**ai_cfg, **(cfg.get("ai_regen") or {})}
        if not (ai_cfg.get("enabled") and ai_cfg.get("api_key")):
            push_log("❌ [NFO重写] AI 治理未启用或缺少 api_key，中止")
            return
        batch_size = REGEN_BATCH_SIZE
        # model 非空时只对本次重写生效（如换用同系列的 -fast 版本提速），不改配置文件
        def live_cfg() -> dict:
            c = load_config()
            merged = {**c.get("ai_governance", ai_cfg), **(c.get("ai_regen") or {}), **({"model": model} if model else {})}
            if "fast" in str(merged.get("model", "")).lower():
                raise RuntimeError("禁止使用 -fast 模型")
            return merged
        dir_call = lambda rel, rels: call_ai_auditor(rel, rels, live_cfg())
        item_call = _regen_item_call(live_cfg)
        budget = limit
        for cat in categories:
            if ai_regen_progress["cancelling"]:
                break
            cat_dir = os.path.join(output_root, "成人", cat)
            if not os.path.isdir(cat_dir):
                continue
            ai_regen_progress["category"] = cat
            groups = list(list_regen_targets(cat_dir, folder_filter).items())
            if budget > 0:
                picked, n = [], 0
                for folder, nfos in groups:
                    if n >= budget:
                        break
                    picked.append((folder, nfos))
                    n += len(nfos)
                groups = picked
            if not groups:
                continue
            total = sum(len(v) for _, v in groups)
            ai_regen_progress["folders_total"] += len(groups)
            ai_regen_progress["nfos_total"] += total
            push_log(f"✍️ [NFO重写] 专区【{cat}】{len(groups)} 个目录 / {total} 个 NFO 开始重写（AI 并发 {workers}，模型 {live_cfg().get('model')}）")
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="regen-item") as item_pool, \
                    ThreadPoolExecutor(max_workers=REGEN_WRITE_WORKERS, thread_name_prefix="regen-write") as write_pool, \
                    ThreadPoolExecutor(max_workers=max(1, min(4, workers)), thread_name_prefix="regen-dir") as pool:
                futs = {pool.submit(regen_folder, folder, nfos, output_root, dir_call, item_call, batch_size, push_log,
                                    item_pool, write_pool): folder
                        for folder, nfos in groups}
                for fut in as_completed(futs):
                    try:
                        st = fut.result()
                    except Exception as e:
                        push_log(f"⚠️ [NFO重写] 目录异常: {os.path.relpath(futs[fut], output_root)}: {type(e).__name__}: {str(e)[:120]}")
                        st = {"done": 0, "failed": 0, "skipped_dir": 1}
                    ai_regen_progress["folders_done"] += 1
                    ai_regen_progress["done"] += st["done"]
                    ai_regen_progress["failed"] += st["failed"]
                    ai_regen_progress["skipped_dirs"] += st["skipped_dir"]
                    if ai_regen_progress["cancelling"]:
                        for f in futs:
                            f.cancel()
            push_log(f"✅ [NFO重写] 专区【{cat}】完成，累计重写 {ai_regen_progress['done']}，失败 {ai_regen_progress['failed']}")
            if limit > 0:
                budget = limit - ai_regen_progress["nfos_total"]
                if budget <= 0:
                    break
        push_log(f"🎉 [NFO重写] 结束：重写 {ai_regen_progress['done']} / {ai_regen_progress['nfos_total']}，失败 {ai_regen_progress['failed']}，目录级失败 {ai_regen_progress['skipped_dirs']}")
    except Exception as e:
        push_log(f"❌ [NFO重写] 异常中止: {type(e).__name__}: {e}")
    finally:
        ai_regen_progress.update({"is_running": False, "cancelling": False, "category": ""})


@app.post("/api/ai/regen_nfo")
def trigger_ai_regen(category: str = "", folder: str = "", limit: int = 0, workers: int = 12, model: str = ""):
    """用当前提示词重写旧 NFO 元数据（保留音视频流）。category 逗号分隔，空=全部非刮削专区；
    folder 为 TreeStrms 下的相对目录（如 成人/欧美/purple bitch）时只处理该目录；已重写过的自动跳过。"""
    if "fast" in model.lower():
        # -fast 版单价高，2026-11-22 用它烧光过网关额度，禁止使用
        return {"status": "rejected", "message": "禁止使用 -fast 模型"}
    output_root = load_config().get("default_output", "/Movies/TreeStrms")
    root = os.path.join(output_root, "成人")
    folder_abs = os.path.join(output_root, folder.strip().strip("/")) if folder.strip() else ""
    with ai_regen_lock:
        if ai_regen_progress["is_running"]:
            return {"status": "busy", "message": "NFO 重写正在进行中", "progress": ai_regen_progress}
        if folder_abs:
            cats = [category_of(os.path.relpath(folder_abs, output_root))]
        elif category.strip():
            cats = [c.strip() for c in category.split(",") if c.strip()]
        else:
            cats = sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)) and d not in REGEN_EXCLUDE)
        locked = [c for c in cats if is_category_locked(c)]
        cats = [c for c in cats if not is_category_locked(c)]
        if not cats:
            return {"status": "locked", "message": f"专区 {'、'.join(locked)} 不参与专区治理，不做 NFO 重写"}
        ai_regen_progress.update({"is_running": True, "cancelling": False, "category": "", "categories": cats, "folders_total": 0,
                                  "folders_done": 0, "nfos_total": 0, "ai_items": 0, "done": 0, "failed": 0, "skipped_dirs": 0})
    threading.Thread(target=_run_ai_regen, args=(cats, folder_abs, max(0, int(limit or 0)), max(1, min(int(workers or 12), 24)), model.strip()),
                     daemon=True).start()
    return {"status": "started", "message": f"NFO 重写已在后台启动（{len(cats)} 个专区）"}


@app.post("/api/ai/regen_nfo/cancel")
def cancel_ai_regen():
    ai_regen_progress["cancelling"] = True
    return {"status": "ok", "message": "已请求停止：正在处理的目录完成后退出"}


@app.post("/api/sync")
def trigger_sync(background_tasks: BackgroundTasks, rule_id: Optional[str] = None):
    if sync_progress["is_syncing"]:
        return {"status": "busy", "message": "已有全量同步正在进行中..."}
    ids = [rule_id] if rule_id else None
    background_tasks.add_task(do_sync_task, ids)
    return {"status": "started", "message": "全量对账任务已在后台启动！"}

@app.get("/api/status")
def get_status():
    return {
        "sync_progress": sync_progress,
        "gov_progress": gov_progress,
        "current_running_job": current_running_job,
        "governance_queue": governance_queue,
        "live_logs": live_log_messages[-300:],
        "history": load_history()[:15],
        "current_delay": get_dynamic_delay(),
        "scraper": scraper_svc.brief(),
        "ai_repair": ai_repair_progress,
        "ai_regen": ai_regen_progress,
    }

@app.get("/", response_class=HTMLResponse)
def index_page():
    html_path = os.path.join(BASE_DIR, "static", "index.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>TreeSTRM 控制台初始化中...</h1>"

def background_scheduler():
    while True:
        try:
            cfg = load_config()
            if cfg.get("auto_sync_enabled"):
                interval_mins = max(5, int(cfg.get("auto_sync_interval_mins") or 30))
                do_sync_task()
                time.sleep(interval_mins * 60)
            else:
                time.sleep(30)
        except Exception:
            time.sleep(30)

threading.Thread(target=background_scheduler, daemon=True).start()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8028)
