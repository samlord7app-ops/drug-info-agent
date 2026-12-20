# -*- coding: utf-8 -*-
"""
臨床 13 題問答 LLM (RAG) 生成引擎與備援調度模組
================================================
核心設計原則：
1. 優先呼叫 LLM（預設 Google Gemini API，亦支援 OpenAI 相容端點），將衛福部 TFDA 官方核定仿單全文作為唯一依據（RAG）生成回答。
2. 剛性防幻覺規則：嚴格禁止回答仿單中沒有記載的內容；仿單未記載則明確回答「衛福部官方仿單目前無相關資料」。
3. 自動容錯備援：若未設定 API Key、Token / 配額用完（HTTP 429 / RESOURCE_EXHAUSTED）、連線逾時或 API 異常，立即無縫降級至原有規則引擎（clinical_qa_engine）。
4. 來源透明標記：每次回覆皆明確標註為「LLM 模型生成」或「規則引擎生成（備援模式與原因）」。
"""

import os
import re
import json
import time
import hashlib
import logging
from typing import Optional, Tuple, Dict, Any

import requests

# 自動載入本機 .env（雲端 Render 則直接讀取系統環境變數）
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logger = logging.getLogger(__name__)

# =============================================================================
# 環境變數設定與模型預設值
# =============================================================================
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_GEMINI_FALLBACK_MODELS = ["gemini-2.5-flash-lite", "gemini-2.0-flash"]
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_LLM_TIMEOUT = 28  # 秒（保留充足空間避免 Gunicorn 120s 逾時）
MAX_INSERT_CONTEXT_CHARS = 42000  # 控制單次送入仿單字元上限以兼顧完整度與 Token 成本

# 簡易記憶體快取：避免同一藥品同一問題重複消耗 Token
_LLM_CACHE: Dict[str, Dict[str, Any]] = {}
_LLM_CACHE_MAX_SIZE = 200

# 配額耗盡冷卻記錄（避免 Token/RPD 用完後每次點擊都卡住等待 429）
_QUOTA_COOLDOWN_UNTIL: Dict[str, float] = {}
QUOTA_COOLDOWN_SECONDS = 60  # 觸發 429/配額耗盡後冷卻 60 秒再重新嘗試 LLM


def _is_in_quota_cooldown(provider_key: str) -> bool:
    until = _QUOTA_COOLDOWN_UNTIL.get(provider_key, 0.0)
    return time.time() < until


def _mark_quota_cooldown(provider_key: str, seconds: int = QUOTA_COOLDOWN_SECONDS) -> None:
    _QUOTA_COOLDOWN_UNTIL[provider_key] = time.time() + seconds


def clear_llm_runtime_state() -> None:
    """清除快取與配額冷卻狀態（供測試或手動重設使用）"""
    _LLM_CACHE.clear()
    _QUOTA_COOLDOWN_UNTIL.clear()


def _get_api_config() -> Dict[str, Any]:
    """讀取目前生效的 LLM 設定（支援 Gemini 與 OpenAI 相容端點）"""
    enabled_raw = (os.environ.get("ENABLE_LLM_QA", "true") or "true").strip().lower()
    enabled = enabled_raw not in ("0", "false", "no", "off")

    gemini_key = (
        os.environ.get("GEMINI_API_KEY")
        or os.environ.get("GOOGLE_API_KEY")
        or ""
    ).strip()
    gemini_model = (
        os.environ.get("GEMINI_MODEL")
        or os.environ.get("LLM_MODEL")
        or DEFAULT_GEMINI_MODEL
    ).strip()

    fallback_env = (os.environ.get("GEMINI_FALLBACK_MODELS") or "").strip()
    if fallback_env:
        gemini_fallbacks = [m.strip() for m in fallback_env.split(",") if m.strip()]
    else:
        gemini_fallbacks = list(DEFAULT_GEMINI_FALLBACK_MODELS)

    openai_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    openai_model = (os.environ.get("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL).strip()
    openai_base_url = (
        os.environ.get("OPENAI_BASE_URL") or DEFAULT_OPENAI_BASE_URL
    ).strip().rstrip("/")

    try:
        timeout = int(os.environ.get("LLM_TIMEOUT_SECONDS", DEFAULT_LLM_TIMEOUT))
    except ValueError:
        timeout = DEFAULT_LLM_TIMEOUT

    return {
        "enabled": enabled,
        "gemini_key": gemini_key,
        "gemini_model": gemini_model,
        "gemini_fallbacks": gemini_fallbacks,
        "openai_key": openai_key,
        "openai_model": openai_model,
        "openai_base_url": openai_base_url,
        "timeout": max(8, min(timeout, 60)),
    }


def get_llm_status_summary() -> Dict[str, Any]:
    """供 /api/health 等端點回報目前 LLM 串接狀態（不外洩金鑰）"""
    cfg = _get_api_config()
    active_provider = None
    active_model = None
    if cfg["enabled"]:
        if cfg["gemini_key"]:
            active_provider = "gemini"
            active_model = cfg["gemini_model"]
        elif cfg["openai_key"]:
            active_provider = "openai"
            active_model = cfg["openai_model"]

    return {
        "llm_enabled": cfg["enabled"],
        "llm_configured": bool(active_provider),
        "primary_provider": active_provider,
        "primary_model": active_model,
        "gemini_configured": bool(cfg["gemini_key"]),
        "openai_configured": bool(cfg["openai_key"]),
        "gemini_in_cooldown": _is_in_quota_cooldown("gemini"),
        "openai_in_cooldown": _is_in_quota_cooldown("openai"),
        "cache_entries": len(_LLM_CACHE),
    }


def build_source_metadata(
    source: str,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    fallback_reason: str = "",
    from_cache: bool = False,
) -> Dict[str, Any]:
    """統一建立生成來源標記資訊與中文字串標籤"""
    if source == "llm":
        model_label = model or "LLM"
        cache_suffix = "（快取）" if from_cache else ""
        engine_label = f"LLM 模型（{model_label}）{cache_suffix}"
        badge = f"🤖 LLM 生成｜{model_label}{cache_suffix}"
        banner = (
            f"> 🤖 **【生成來源：LLM 大型語言模型（`{model_label}`）{cache_suffix}】** "
            f"本回覆由 AI 模型嚴格依據衛福部官方核定仿單原文生成。"
        )
        return {
            "generation_source": "llm",
            "generation_engine": engine_label,
            "generation_badge": badge,
            "generation_banner": banner,
            "llm_model": model_label,
            "llm_provider": provider or "",
            "fallback_reason": "",
            "from_cache": from_cache,
        }

    reason_text = fallback_reason.strip() or "啟用規則引擎備援"
    engine_label = "規則引擎（備援模式）"
    badge = f"⚙️ 規則引擎生成（備援：{reason_text}）"
    banner = (
        f"> ⚙️ **【生成來源：規則引擎（備援模式）】** "
        f"觸發原因：{reason_text}（自動切換至官方仿單規則檢索引擎回覆）。"
    )
    return {
        "generation_source": "rule_engine",
        "generation_engine": engine_label,
        "generation_badge": badge,
        "generation_banner": banner,
        "llm_model": None,
        "llm_provider": None,
        "fallback_reason": reason_text,
        "from_cache": False,
    }


def prepend_source_banner(markdown_text: str, meta: Dict[str, Any]) -> str:
    """於回覆文字最上方加入明確的生成來源註記（避免重複疊加）"""
    if not markdown_text:
        return markdown_text
    if "【生成來源：" in markdown_text[:180]:
        return markdown_text
    banner = meta.get("generation_banner", "")
    if not banner:
        return markdown_text
    return f"{banner}\n\n{markdown_text}"


def _clean_text_for_llm(raw_text: str) -> str:
    """使用既有仿單清理器將 HTML/雜訊轉為乾淨中文段落"""
    if not raw_text:
        return ""
    try:
        from clinical_qa_engine import clean_clinical_html
        return clean_clinical_html(str(raw_text))
    except Exception:
        text = re.sub(r"<[^>]+>", " ", str(raw_text))
        return re.sub(r"\s+", " ", text).strip()


def build_insert_context_for_llm(drug_info: dict, q_id: Optional[int] = None) -> Tuple[str, int]:
    """
    將衛福部 TFDA 仿單結構化欄位與全文整理成乾淨、無冗餘的上下文給 LLM 閱讀。
    回傳 (context_str, raw_insert_char_count)。
    """
    cname = drug_info.get("cname") or drug_info.get("drug_name_zh") or "未提供中文品名"
    ename = drug_info.get("ename") or drug_info.get("drug_name_en") or ""
    lic_id = drug_info.get("license_id") or drug_info.get("lic_id") or ""
    ingredient = drug_info.get("ingredient") or ""
    dosage_form = drug_info.get("dosage_form") or drug_info.get("form") or ""
    manufacturer = drug_info.get("manufacturer") or ""
    revision_date = drug_info.get("revision_date") or ""

    header_lines = [
        "【衛福部食藥署 TFDA 藥品基本資料】",
        f"- 中文品名：{cname}",
        f"- 英文品名：{ename}" if ename else "",
        f"- 許可證字號：{lic_id}" if lic_id else "",
        f"- 主成分：{ingredient}" if ingredient else "",
        f"- 劑型：{dosage_form}" if dosage_form else "",
        f"- 製造廠／申請商：{manufacturer}" if manufacturer else "",
        f"- 仿單修訂日期：{revision_date}" if revision_date else "",
    ]
    header = "\n".join([l for l in header_lines if l])

    # 依題號決定優先呈現的仿單章節順序，避免超長仿單被截斷時漏掉關鍵章節
    section_defs = [
        ("indications", "適應症"),
        ("dosage", "用法用量"),
        ("special_populations", "特殊族群之使用（兒童／老年／懷孕哺乳／肝腎功能）"),
        ("contraindications", "禁忌"),
        ("special_warnings", "警語與特別注意事項"),
        ("precautions", "使用注意事項"),
        ("interactions", "藥物與食物交互作用"),
        ("adverse_effects", "不良反應／副作用"),
        ("overdose", "過量"),
        ("storage", "貯存條件與架儲期"),
        ("patient_info", "病人用藥須知"),
        ("pharmacology", "藥理特性與藥動學"),
        ("characteristics", "劑型性狀與調配特性"),
    ]

    priority_by_qid = {
        1: ["indications", "pharmacology"],
        2: ["dosage", "characteristics", "patient_info", "storage"],
        3: ["special_populations", "dosage", "precautions", "pharmacology"],
        4: ["special_populations", "contraindications", "precautions", "special_warnings"],
        5: ["special_populations", "dosage", "indications", "contraindications", "precautions"],
        6: ["special_populations", "dosage", "interactions", "precautions", "pharmacology"],
        7: ["special_populations", "dosage", "contraindications", "pharmacology"],
        8: ["dosage", "characteristics", "storage", "precautions", "interactions"],
        9: ["interactions", "precautions", "special_warnings", "dosage"],
        10: ["adverse_effects", "special_warnings", "precautions"],
        11: ["special_warnings", "contraindications", "precautions", "patient_info"],
        12: ["precautions", "special_warnings", "dosage", "interactions", "pharmacology"],
        13: ["dosage", "patient_info", "precautions"],
    }

    priority_keys = priority_by_qid.get(q_id, [])
    ordered_defs = sorted(
        section_defs,
        key=lambda item: (
            0 if item[0] in priority_keys else 1,
            priority_keys.index(item[0]) if item[0] in priority_keys else 99,
        ),
    )

    section_blocks = []
    seen_fingerprints = set()
    total_section_chars = 0

    for key, label in ordered_defs:
        raw_val = drug_info.get(key) or ""
        cleaned = _clean_text_for_llm(raw_val)
        if not cleaned or len(cleaned) < 4:
            continue
        fp = hashlib.md5(cleaned[:400].encode("utf-8", errors="ignore")).hexdigest()
        if fp in seen_fingerprints:
            continue
        seen_fingerprints.add(fp)
        section_blocks.append(f"### 【仿單章節：{label}】\n{cleaned}")
        total_section_chars += len(cleaned)

    # 補充全文（full_text / insert_text），若章節尚未涵蓋完整內容
    full_raw = drug_info.get("full_text") or drug_info.get("insert_text") or ""
    full_clean = _clean_text_for_llm(full_raw)
    full_fp = hashlib.md5(full_clean[:400].encode("utf-8", errors="ignore")).hexdigest() if full_clean else ""

    if full_clean and len(full_clean) > 30 and full_fp not in seen_fingerprints:
        # 避免全文完全重複已經收集的章節，但若全文明顯較長則附上完整原文
        if len(full_clean) > total_section_chars * 0.8 or total_section_chars < 500:
            section_blocks.append(f"### 【衛福部官方仿單全文內容】\n{full_clean}")

    insert_body = "\n\n".join(section_blocks).strip()
    raw_content_len = len(insert_body)

    if len(insert_body) > MAX_INSERT_CONTEXT_CHARS:
        # 保留前面高優先級章節，截斷過長尾端並註明
        insert_body = (
            insert_body[:MAX_INSERT_CONTEXT_CHARS]
            + "\n\n（註：因仿單全文極長，已優先保留與本題最相關之官方章節內容）"
        )

    context = f"{header}\n\n{insert_body}" if insert_body else header
    return context, raw_content_len


def _build_prompts(question: str, q_id: Optional[int], drug_info: dict, insert_context: str) -> Tuple[str, str]:
    """建構嚴格防幻覺之 System Prompt 與 User Prompt（單次呼叫同步產出雙軌回覆）"""
    cname = drug_info.get("cname") or drug_info.get("drug_name_zh") or "此藥品"
    ename = drug_info.get("ename") or drug_info.get("drug_name_en") or ""
    lic_id = drug_info.get("license_id") or drug_info.get("lic_id") or ""
    q_label = f"第 {q_id:02d} 題：{question}" if q_id else question

    system_prompt = """你是台灣醫院的資深臨床藥師，負責依據「衛生福利部食品藥物管理署（TFDA）官方核定仿單原文」回答民眾與醫療人員關於藥品的 13 類臨床問題。

你必須嚴格遵守以下【最高剛性安全原則】，違反任何一條都屬於嚴重醫療錯誤：
1. 【絕對禁止無中生有（零幻覺）】：
   - 你「只能」根據下方提供的【TFDA 官方仿單原文】作答。
   - 絕對不可以自行捏造、猜測或憑外部記憶補上仿單沒有寫到的內容（例如：仿單沒寫「18歲以下禁用」就絕對不能說「18歲以下不可用」；仿單沒寫拔牙需停藥幾天，就絕對不能自己編造天數；仿單沒寫發生率百分比，就不要自己編數字）。
   - 如果提供的官方仿單原文中「確實沒有提及」與該問題相關的資料，請在回答開頭直接、誠實地寫明：「**衛福部官方核定仿單目前無相關資料**」，並說明建議由主治醫師或藥師依個別病況評估，切勿硬湊答案。
2. 【杜絕罐頭與張冠李戴】：
   - 禁止套用與本藥品劑型或藥理完全無關的制式罐頭（例如：胃藥絕不可寫降血壓／降血糖姿勢性低血壓警語；口服錠劑絕不可寫點滴調配；注射針劑絕不可寫切藥丸磨粉）。
   - 所有衛教提醒與照護建議必須緊扣本藥品之實際劑型、給藥途徑與仿單記載內容。
3. 【語意完整與因果清楚】：
   - 若仿單提及特定族群與其他藥品的交互作用（例如 PPI 胃藥對老年患者併用 Digoxin 時需監測血中濃度），務必講清楚「前提條件」與「機轉」（例如明確區分「單純老年人不須調整劑量」與「若同時服用心臟藥 Digoxin 才須監測濃度」），避免造成民眾誤解恐慌。
   - 若本題詢問 IV 相容性／注射調配（第 8 題），而本藥品明明是口服藥／外用藥／非注射劑型，請直接指出本藥品劑型非靜脈注射針劑，不適用 IV 點滴稀釋配伍。
4. 【輸出格式要求】：
   - 必須回傳合法的 JSON 物件，且只包含兩個字串欄位：`"patient_answer"` 與 `"professional_answer"`。
   - 兩個欄位皆使用繁體中文（台灣醫療用語）與清晰的 Markdown 排版（標題、條列、粗體重點），勿在開頭自行添加「生成來源」橫幅（系統會自動加上），亦勿自行加上免責聲明（系統會統一附加）。

【patient_answer（一般民眾白話易懂版）撰寫規範】：
- 目標讀者：一般病人與家屬。語氣親切、易懂、不堆砌難懂術語；若需提到專有名詞（如 Digoxin、eGFR、PPI）請順手以白話括號解釋。
- 結構建議：
  - `### 💡 【結論速覽（藥品名＋問題核心）】`：先用 1～3 句最直白的話給出結論（若仿單無記載，直接標明「衛福部官方仿單目前無相關資料」）。
  - `### 📋 【衛福部官方仿單重點白話整理】`：依仿單原文整理重點，不照抄生硬亂碼，但忠實保留關鍵劑量、年齡、禁忌或條件。
  - `### 🚨 【用藥安全與就醫提醒】`：僅列出與本藥品及本題高度相關的就醫警訊或實務注意事項（若仿單無相關警訊則簡要提醒遵循醫囑）。

【professional_answer（醫護／藥師專業版）撰寫規範】：
- 目標讀者：醫師、藥師、護理師。精準、簡潔、條理分明。
- 結構建議：
  - `### 🎯 【臨床問題結論摘要】`：直指臨床決策重點（劑量調整、禁忌、監測指標或「官方仿單目前無相關記載」）。
  - `### 📋 【衛福部核定仿單依據與條文摘錄】`：具體摘錄並整理仿單中的相關原文依據、數據或章節重點（用 `>` 引述關鍵原文）。
  - `### 🩺 【臨床藥事照護與監測重點】`：依據仿單記載整理藥動學／交互作用機轉、監測項目與紅旗警訊。"""

    user_prompt = f"""請嚴格依據以下【衛福部官方核定仿單原文】，針對指定藥品回答臨床諮詢問題。

【諮詢藥品】：{cname} {f"({ename})" if ename else ""} {f"[{lic_id}]" if lic_id else ""}
【諮詢問題】：{q_label}

==================== 衛福部官方核定仿單原文開始 ====================
{insert_context}
==================== 衛福部官方核定仿單原文結束 ====================

請再次確認：
1. 只能根據上方仿單原文回答，絕對不可加入仿單未記載之年齡限制、停藥天數或劑量建議；沒寫就誠實註明「衛福部官方仿單目前無相關資料」。
2. 請以 JSON 格式回傳 `{{"patient_answer": "...", "professional_answer": "..."}}`。"""

    return system_prompt, user_prompt


def _parse_llm_json_payload(raw_text: str) -> Optional[Dict[str, str]]:
    """穩健解析 LLM 回傳之 JSON（支援移除 ```json 圍欄與輕微修復）"""
    if not raw_text:
        return None
    cleaned = raw_text.strip()
    # 移除 markdown code block 包裝
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, flags=re.I)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    # 嘗試直接解析
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            pa = str(obj.get("patient_answer") or "").strip()
            pro = str(obj.get("professional_answer") or "").strip()
            if pa or pro:
                return {
                    "patient_answer": pa or pro,
                    "professional_answer": pro or pa,
                }
    except Exception:
        pass

    # 嘗試擷取最外層 { ... }
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(cleaned[start : end + 1])
            if isinstance(obj, dict):
                pa = str(obj.get("patient_answer") or "").strip()
                pro = str(obj.get("professional_answer") or "").strip()
                if pa or pro:
                    return {
                        "patient_answer": pa or pro,
                        "professional_answer": pro or pa,
                    }
        except Exception:
            pass

    return None


def _classify_http_error(status_code: int, body_text: str) -> Tuple[str, str]:
    """將 HTTP 錯誤分類為 (error_code, 中文原因描述)"""
    low = (body_text or "").lower()
    if status_code == 429 or any(
        kw in low
        for kw in (
            "resource_exhausted",
            "quota",
            "rate limit",
            "rate_limit",
            "insufficient_quota",
            "exceeded your current quota",
            "billing",
            "token",
        )
    ):
        return "quota_exhausted", "LLM Token 或 API 配額已用完"
    if status_code in (401, 403) or any(
        kw in low for kw in ("api_key_invalid", "invalid api key", "permission_denied", "unauthorized")
    ):
        return "auth_error", "LLM API Key 無效或權限不足"
    if status_code == 404 or "not_found" in low:
        return "model_not_found", f"指定的 LLM 模型不存在或已下架（HTTP {status_code}）"
    if status_code >= 500:
        return "server_error", f"LLM 雲端服務暫時異常（HTTP {status_code}）"
    return "api_error", f"LLM API 呼叫失敗（HTTP {status_code}）"


def _call_gemini_model(
    api_key: str,
    model_name: str,
    system_prompt: str,
    user_prompt: str,
    timeout: int,
) -> Tuple[Optional[Dict[str, str]], Optional[str], Optional[str]]:
    """
    呼叫單一 Gemini 模型。
    回傳 (parsed_dict, error_code, error_reason)
    """
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "topP": 0.9,
            "maxOutputTokens": 4096,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "patient_answer": {"type": "STRING"},
                    "professional_answer": {"type": "STRING"},
                },
                "required": ["patient_answer", "professional_answer"],
            },
        },
    }

    try:
        resp = requests.post(
            url,
            params={"key": api_key},
            headers={"Content-Type": "application/json"},
            json=payload,
            timeout=timeout,
        )
    except requests.Timeout:
        return None, "timeout", "LLM 連線逾時"
    except requests.RequestException as e:
        logger.warning("Gemini network error (%s): %s", model_name, e)
        return None, "network_error", "LLM 網路連線失敗"

    if resp.status_code != 200:
        err_code, err_reason = _classify_http_error(resp.status_code, resp.text)
        logger.warning("Gemini API error (%s) [%s]: %s", model_name, resp.status_code, resp.text[:300])
        return None, err_code, err_reason

    try:
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            block_reason = (data.get("promptFeedback") or {}).get("blockReason", "")
            return None, "empty_response", f"LLM 未回傳內容（{block_reason or '無候選結果'}）"
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()
    except Exception as e:
        logger.warning("Gemini response parse exception (%s): %s", model_name, e)
        return None, "invalid_response", "LLM 回應解析失敗"

    parsed = _parse_llm_json_payload(text)
    if not parsed:
        logger.warning("Gemini returned non-JSON payload (%s): %s", model_name, text[:250])
        return None, "invalid_response", "LLM 回傳格式異常"

    return parsed, None, None


def _call_openai_compatible(
    api_key: str,
    base_url: str,
    model_name: str,
    system_prompt: str,
    user_prompt: str,
    timeout: int,
) -> Tuple[Optional[Dict[str, str]], Optional[str], Optional[str]]:
    """呼叫 OpenAI 或相容 API 端點（作為可選第二 LLM 供應商）"""
    url = f"{base_url}/chat/completions"
    payload = {
        "model": model_name,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    try:
        resp = requests.post(
            url,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            json=payload,
            timeout=timeout,
        )
    except requests.Timeout:
        return None, "timeout", "LLM 連線逾時"
    except requests.RequestException as e:
        logger.warning("OpenAI-compatible network error (%s): %s", model_name, e)
        return None, "network_error", "LLM 網路連線失敗"

    if resp.status_code != 200:
        err_code, err_reason = _classify_http_error(resp.status_code, resp.text)
        logger.warning("OpenAI-compatible error (%s) [%s]: %s", model_name, resp.status_code, resp.text[:300])
        return None, err_code, err_reason

    try:
        data = resp.json()
        choices = data.get("choices") or []
        text = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
    except Exception as e:
        logger.warning("OpenAI-compatible parse exception: %s", e)
        return None, "invalid_response", "LLM 回應解析失敗"

    parsed = _parse_llm_json_payload(text)
    if not parsed:
        return None, "invalid_response", "LLM 回傳格式異常"

    return parsed, None, None


def generate_llm_clinical_qa_dual(
    question: str,
    drug_info: dict,
    q_id: Optional[int] = None,
) -> Tuple[Optional[Dict[str, str]], Dict[str, Any]]:
    """
    嘗試使用 LLM 產生雙軌（民眾白話版＋醫療專業版）臨床問答。

    回傳：
      (qa_pair, meta)
      - 成功時：qa_pair = {"patient_answer": "...", "professional_answer": "..."}
                meta["generation_source"] == "llm"
      - 失敗／應切換備援時：qa_pair = None
                meta["generation_source"] == "rule_engine"
                meta["fallback_reason"] 詳述原因（如「未設定 LLM API Key」、「LLM Token 或 API 配額已用完」等）
    """
    cfg = _get_api_config()
    if not cfg["enabled"]:
        return None, build_source_metadata("rule_engine", fallback_reason="已透過設定停用 LLM 模式")

    if not cfg["gemini_key"] and not cfg["openai_key"]:
        return None, build_source_metadata("rule_engine", fallback_reason="尚未設定 LLM API Key")

    insert_context, raw_content_len = build_insert_context_for_llm(drug_info, q_id=q_id)
    if raw_content_len < 30:
        return None, build_source_metadata("rule_engine", fallback_reason="未取得足夠之官方仿單內文")

    # 檢查快取（相同藥品許可證 + 相同問題 + 相同仿單雜湊直接復用，省 Token）
    lic_id = str(drug_info.get("license_id") or drug_info.get("cname") or "").strip()
    ctx_hash = hashlib.md5(insert_context[:3000].encode("utf-8", errors="ignore")).hexdigest()[:10]
    cache_key = f"{lic_id}|{q_id}|{question.strip()}|{ctx_hash}"
    cached = _LLM_CACHE.get(cache_key)
    if cached:
        meta = build_source_metadata(
            "llm",
            model=cached["model"],
            provider=cached["provider"],
            from_cache=True,
        )
        return {
            "patient_answer": cached["patient_answer"],
            "professional_answer": cached["professional_answer"],
        }, meta

    system_prompt, user_prompt = _build_prompts(question, q_id, drug_info, insert_context)
    last_reason = "LLM 呼叫失敗"

    # 1. 優先嘗試 Google Gemini
    if cfg["gemini_key"]:
        if _is_in_quota_cooldown("gemini"):
            last_reason = "LLM Token 或 API 配額已用完（冷卻備援中）"
        else:
            models_to_try = [cfg["gemini_model"]]
            for fb in cfg["gemini_fallbacks"]:
                if fb and fb not in models_to_try:
                    models_to_try.append(fb)

            all_quota_exhausted = True
            for model_name in models_to_try:
                parsed, err_code, err_reason = _call_gemini_model(
                    api_key=cfg["gemini_key"],
                    model_name=model_name,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    timeout=cfg["timeout"],
                )
                if parsed:
                    if len(_LLM_CACHE) >= _LLM_CACHE_MAX_SIZE:
                        _LLM_CACHE.pop(next(iter(_LLM_CACHE)))
                    _LLM_CACHE[cache_key] = {
                        "patient_answer": parsed["patient_answer"],
                        "professional_answer": parsed["professional_answer"],
                        "model": model_name,
                        "provider": "gemini",
                    }
                    meta = build_source_metadata("llm", model=model_name, provider="gemini", from_cache=False)
                    return parsed, meta

                last_reason = err_reason or last_reason
                if err_code != "quota_exhausted":
                    all_quota_exhausted = False
                # 金鑰錯誤或網路斷線不用再試其他 Gemini 模型
                if err_code in ("auth_error", "network_error", "timeout"):
                    break

            if all_quota_exhausted:
                _mark_quota_cooldown("gemini")

    # 2. 若另有設定 OpenAI 相容端點，作為第二 LLM 備援
    if cfg["openai_key"]:
        if _is_in_quota_cooldown("openai"):
            last_reason = "LLM Token 或 API 配額已用完（冷卻備援中）"
        else:
            parsed, err_code, err_reason = _call_openai_compatible(
                api_key=cfg["openai_key"],
                base_url=cfg["openai_base_url"],
                model_name=cfg["openai_model"],
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                timeout=cfg["timeout"],
            )
            if parsed:
                if len(_LLM_CACHE) >= _LLM_CACHE_MAX_SIZE:
                    _LLM_CACHE.pop(next(iter(_LLM_CACHE)))
                _LLM_CACHE[cache_key] = {
                    "patient_answer": parsed["patient_answer"],
                    "professional_answer": parsed["professional_answer"],
                    "model": cfg["openai_model"],
                    "provider": "openai",
                }
                meta = build_source_metadata("llm", model=cfg["openai_model"], provider="openai", from_cache=False)
                return parsed, meta

            last_reason = err_reason or last_reason
            if err_code == "quota_exhausted":
                _mark_quota_cooldown("openai")

    # 3. 全部 LLM 路徑皆不可用 -> 通知上層切換至規則引擎
    return None, build_source_metadata("rule_engine", fallback_reason=last_reason)
