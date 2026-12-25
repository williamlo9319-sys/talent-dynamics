import streamlit as st
import plotly.graph_objects as go
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
import matplotlib.font_manager as fm
from fpdf import FPDF
import html
import os
import io
import re
import csv
import json
import uuid
import time
import platform
import glob
from datetime import datetime
from typing import Any, TypedDict, cast
from matplotlib.projections.polar import PolarAxes
import gspread
from gspread.utils import ValueInputOption
from google.oauth2.service_account import Credentials


class QuestionItem(TypedDict):
    id: int
    q: str
    opts: dict[str, str]

# --- 跨平台中文字型偵測 ---
def get_chinese_font():
    """回傳 (matplotlib字型名, fpdf字型路徑)"""
    if platform.system() == 'Windows':
        return 'Microsoft JhengHei', 'C:\\Windows\\Fonts\\msjh.ttc'
    else:
        # Linux (Streamlit Cloud) - 使用 Noto Sans CJK
        noto_paths = glob.glob('/usr/share/fonts/**/NotoSansCJK*.ttc', recursive=True)
        if noto_paths:
            font_path = noto_paths[0]
            fm.fontManager.addfont(font_path)
            # 找到字型名稱
            for f in fm.fontManager.ttflist:
                if 'Noto Sans CJK' in f.name and 'TC' in f.name:
                    return f.name, font_path
            return 'Noto Sans CJK TC', font_path
        return 'sans-serif', None

CN_FONT_NAME, CN_FONT_PATH = get_chinese_font()

# --- 載入八大天賦順流致富法則 ---
def load_wealth_rules():
    rules_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wealth_rules.json")
    if not os.path.isfile(rules_path):
        return {}
    try:
        with open(rules_path, "r", encoding="utf-8") as f:
            items = json.load(f)
        return {f"{item['name']} ({item['en']})": item for item in items}
    except Exception:
        return {}

WEALTH_RULES = load_wealth_rules()

# --- 作答一致性檢查 ---
def evaluate_consistency(responses, scores):
    """比對對立題與分數分佈，回傳 (等級, 徽章文字, 衝突明細列表)"""
    opposite = {"D": "T", "T": "D", "B": "S", "S": "B"}
    name_map = {"D": "發電機", "B": "火焰", "T": "節奏", "S": "鋼鐵"}
    flags = []

    weakest = opposite.get(responses.get(18, ""), "")
    strongest = responses.get(23, "")
    if weakest and weakest == strongest:
        flags.append(f"Q18(最弱) 與 Q23(最擅長) 同為【{name_map[weakest]}】")

    never_like = opposite.get(responses.get(22, ""), "")
    if never_like:
        if never_like == responses.get(1, ""):
            flags.append(f"Q22(絕不會) 與 Q1(朋友覺得) 同為【{name_map[never_like]}】")
        if never_like == responses.get(21, ""):
            flags.append(f"Q22(絕不會) 與 Q21(公認特質) 同為【{name_map[never_like]}】")

    vals = list(scores.values())
    if vals and (max(vals) - min(vals) <= 2):
        flags.append(f"四項分數過於平均（{min(vals)}～{max(vals)} 分），傾向不明顯")

    if not flags:
        return "高", "🟢 作答一致（高可信）", flags
    if len(flags) == 1:
        return "中", "🟡 輕微矛盾（1 處）", flags
    return "低", f"🔴 疑似亂答／無明顯傾向（{len(flags)} 處）", flags

# --- 檔名淨化 ---
def sanitize_filename(name):
    return re.sub(r'[\\/:*?"<>|\r\n]+', '_', str(name)).strip() or "受測者"

# --- 決策速度風格 ---
def get_speed_style(duration_sec):
    """依作答秒數回傳 (emoji, 標籤名稱, 短評)"""
    if duration_sec < 45:
        return "⚡", "閃電直覺派", "憑第一直覺迅速出手"
    if duration_sec <= 120:
        return "🎯", "流暢節奏派", "節奏明快、拿捏精準"
    return "🔍", "深度思考派", "細心權衡每個細節"

# --- 數據紀錄與查詢功能（支援 Google 試算表雲端永久同步 + 本機 CSV 雙寫備援）---
CSV_HEADER: list[str] = (
    ["Timestamp", "Name", "Email"]
    + [f"Q{i + 1}" for i in range(25)]
    + ["Dynamo%", "Blaze%", "Tempo%", "Steel%", "FinalProfile", "Consistency", "DurationSec", "RecordID"]
)
GSHEET_SCOPES: list[str] = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]


def _get_gsheet_config() -> tuple[str, str, dict[str, Any]] | None:
    """讀取 st.secrets 中的 [gsheets] 與 [gcp_service_account]；未設定則回傳 None"""
    try:
        if "gsheets" not in st.secrets or "gcp_service_account" not in st.secrets:
            return None
        gs_sec = st.secrets["gsheets"]
        sheet_url = str(gs_sec.get("sheet_url", "") or "").strip()
        ws_name = str(gs_sec.get("worksheet", "測驗紀錄") or "測驗紀錄").strip()
        if not sheet_url:
            return None
        sa_dict: dict[str, Any] = {str(k): v for k, v in dict(st.secrets["gcp_service_account"]).items()}
        pkey = str(sa_dict.get("private_key", "") or "")
        if "BEGIN PRIVATE KEY" not in pkey or not sa_dict.get("client_email"):
            return None
        sa_dict["private_key"] = pkey.replace("\\n", "\n")
        return sheet_url, ws_name, sa_dict
    except Exception:
        return None


@st.cache_resource(show_spinner=False)
def _get_gspread_client(creds_json: str) -> gspread.Client:
    info = json.loads(creds_json)
    creds = Credentials.from_service_account_info(info, scopes=GSHEET_SCOPES)
    return gspread.authorize(creds)


def _open_gsheet_worksheet() -> tuple[gspread.Worksheet | None, str]:
    """開啟目標 Google 試算表分頁並確保第 1 列有標準標頭；回傳 (worksheet, error_msg)"""
    cfg = _get_gsheet_config()
    if cfg is None:
        return None, ""
    sheet_url, ws_name, sa_dict = cfg
    client_email = str(sa_dict.get("client_email", ""))
    try:
        client = _get_gspread_client(json.dumps(sa_dict, sort_keys=True))
        sh = client.open_by_url(sheet_url) if "http" in sheet_url else client.open_by_key(sheet_url)
        if ws_name:
            try:
                ws = sh.worksheet(ws_name)
            except gspread.WorksheetNotFound:
                first_ws = sh.sheet1
                if not first_ws.row_values(1):
                    first_ws.update_title(ws_name)
                    ws = first_ws
                else:
                    ws = sh.add_worksheet(title=ws_name, rows=1000, cols=len(CSV_HEADER) + 4)
        else:
            ws = sh.sheet1

        first_row = ws.row_values(1)
        if not first_row:
            ws.append_row(CSV_HEADER, value_input_option=ValueInputOption.raw)
        return ws, ""
    except PermissionError:
        return None, f"權限不足（403）：請到該 Google 試算表右上角點「共用」，將 `{client_email}` 設為「編輯者」。"
    except Exception as e:
        err_txt = str(e)
        if "403" in err_txt or "PERMISSION_DENIED" in err_txt:
            return None, f"權限不足（403）：請確認 Google Cloud 已啟用 Google Sheets API / Drive API，且試算表已共用給 `{client_email}`（編輯者）。"
        return None, f"連線失敗：{err_txt}"


@st.cache_data(ttl=20, show_spinner=False)
def _fetch_gsheet_records_cached(sheet_url: str, ws_name: str) -> list[dict[str, str]]:
    ws, err = _open_gsheet_worksheet()
    if ws is None or err:
        return []
    all_vals = ws.get_all_values()
    if len(all_vals) < 2:
        return []
    hdr = [c.strip() for c in all_vals[0]]
    out: list[dict[str, str]] = []
    for raw_r in all_vals[1:]:
        if not any(c.strip() for c in raw_r):
            continue
        rec = {hdr[i]: (raw_r[i] if i < len(raw_r) else "") for i in range(len(hdr)) if hdr[i]}
        out.append(rec)
    return out


def _record_dedup_key(rec: dict[str, str]) -> str:
    rid = (rec.get("RecordID") or "").strip()
    if rid:
        return f"rid:{rid}"
    return f"ts:{(rec.get('Timestamp') or '').strip()}|{(rec.get('Name') or '').strip()}|{(rec.get('FinalProfile') or '').strip()}"


def _load_local_csv_records() -> list[dict[str, str]]:
    file_path = "results_log.csv"
    if not os.path.isfile(file_path):
        return []
    try:
        with open(file_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            return [
                {str(k): str(v or "") for k, v in r.items() if k is not None}
                for r in reader
                if any((v or "").strip() for v in r.values())
            ]
    except Exception:
        return []


def log_results_to_csv(name, email, responses, scores, final_profile, consistency_note="高", duration_sec=0.0):
    file_path = "results_log.csv"
    file_exists = os.path.isfile(file_path)
    rid = uuid.uuid4().hex[:8]

    total = sum(scores.values()) if sum(scores.values()) > 0 else 1
    d_pct = round((scores["D"] / total) * 100)
    b_pct = round((scores["B"] / total) * 100)
    t_pct = round((scores["T"] / total) * 100)
    s_pct = round((scores["S"] / total) * 100)

    ans_row = [responses.get(i + 1, "") for i in range(25)]
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    row = [timestamp, name, email] + ans_row + [d_pct, b_pct, t_pct, s_pct, final_profile, consistency_note, duration_sec, rid]

    # 1. 優先寫入 Google 試算表（若已設定雲端 Secrets）
    ws, _ = _open_gsheet_worksheet()
    if ws is not None:
        try:
            ws.append_row([str(v) for v in row], value_input_option=ValueInputOption.user_entered)
            _fetch_gsheet_records_cached.clear()
        except Exception:
            pass

    # 2. 同步寫入本機 CSV 作為快取與備援
    try:
        if file_exists:
            with open(file_path, "r", encoding="utf-8-sig", newline="") as f:
                existing_header = next(csv.reader(f), None)
            if existing_header != CSV_HEADER:
                os.replace(file_path, f"results_log_備份_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
                file_exists = False

        with open(file_path, "a", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow(CSV_HEADER)
            writer.writerow(row)
    except Exception:
        pass
    return rid


def sync_local_records_to_gsheet() -> tuple[int, str]:
    """將本機 results_log.csv 中尚未存在於 Google 試算表的舊紀錄批次補傳上雲端"""
    ws, err = _open_gsheet_worksheet()
    if ws is None:
        return 0, err or "尚未設定 Google 試算表 Secrets"
    try:
        _fetch_gsheet_records_cached.clear()
        cfg = _get_gsheet_config()
        cloud_recs = _fetch_gsheet_records_cached(cfg[0], cfg[1]) if cfg else []
        cloud_keys = {_record_dedup_key(r) for r in cloud_recs}
        local_recs = _load_local_csv_records()
        missing_rows: list[list[str]] = []
        for r in local_recs:
            if _record_dedup_key(r) not in cloud_keys:
                missing_rows.append([r.get(col, "") or "" for col in CSV_HEADER])
        if missing_rows:
            ws.append_rows(missing_rows, value_input_option=ValueInputOption.user_entered)
            _fetch_gsheet_records_cached.clear()
        return len(missing_rows), ""
    except Exception as e:
        return 0, str(e)


def records_to_csv_bytes(records: list[dict[str, str]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_HEADER)
    for r in records:
        writer.writerow([r.get(col, "") for col in CSV_HEADER])
    return buf.getvalue().encode("utf-8-sig")


def delete_records(recs: list[dict[str, str]]) -> tuple[int, str]:
    """批次從 Google 試算表與本機 results_log.csv 刪除多筆紀錄（單次 batch_update 防 API 限流）"""
    target_keys = {_record_dedup_key(r) for r in recs}
    if not target_keys:
        return 0, ""
    errors: list[str] = []
    deleted_cnt = 0

    # 1. 從 Google 試算表批次刪除（由下往上送出 deleteDimension，避免列號位移）
    ws, gs_err = _open_gsheet_worksheet()
    if gs_err:
        errors.append(gs_err)
    elif ws is not None:
        try:
            all_vals = ws.get_all_values()
            if len(all_vals) >= 2:
                hdr = [c.strip() for c in all_vals[0]]
                row_indices_0: list[int] = []
                for idx0, raw_r in enumerate(all_vals[1:], start=1):
                    row_dict = {hdr[i]: (raw_r[i] if i < len(raw_r) else "") for i in range(len(hdr)) if hdr[i]}
                    if _record_dedup_key(row_dict) in target_keys:
                        row_indices_0.append(idx0)
                if row_indices_0:
                    requests = [
                        {
                            "deleteDimension": {
                                "range": {
                                    "sheetId": ws.id,
                                    "dimension": "ROWS",
                                    "startIndex": r0,
                                    "endIndex": r0 + 1,
                                }
                            }
                        }
                        for r0 in sorted(row_indices_0, reverse=True)
                    ]
                    ws.spreadsheet.batch_update({"requests": requests})
                    deleted_cnt = max(deleted_cnt, len(row_indices_0))
                _fetch_gsheet_records_cached.clear()
        except Exception as e:
            errors.append(f"雲端刪除失敗：{e}")

    # 2. 從本機 CSV 批次刪除
    file_path = "results_log.csv"
    if os.path.isfile(file_path):
        try:
            with open(file_path, "r", encoding="utf-8-sig", newline="") as f:
                all_csv_rows = list(csv.reader(f))
            if all_csv_rows:
                hdr = [c.strip() for c in all_csv_rows[0]]
                kept_rows: list[list[str]] = [all_csv_rows[0]]
                local_removed = 0
                for raw_r in all_csv_rows[1:]:
                    if not any(c.strip() for c in raw_r):
                        continue
                    row_dict = {hdr[i]: (raw_r[i] if i < len(raw_r) else "") for i in range(len(hdr)) if hdr[i]}
                    if _record_dedup_key(row_dict) in target_keys:
                        local_removed += 1
                    else:
                        kept_rows.append(raw_r)
                if local_removed > 0:
                    with open(file_path, "w", encoding="utf-8-sig", newline="") as f:
                        csv.writer(f).writerows(kept_rows)
                    deleted_cnt = max(deleted_cnt, local_removed)
        except Exception as e:
            errors.append(f"本機刪除失敗：{e}")

    if errors:
        return deleted_cnt, "；".join(errors)
    return deleted_cnt, ""


def delete_record(rec: dict[str, str]) -> tuple[bool, str]:
    """同時從 Google 試算表與本機 results_log.csv 刪除指定紀錄"""
    _, err = delete_records([rec])
    return (not err), err


def load_all_records() -> list[dict[str, str]]:
    """合併讀取 Google 試算表（雲端永久資料）與本機 CSV（自動依 RecordID 去重）"""
    merged: list[dict[str, str]] = []
    seen: set[str] = set()

    cfg = _get_gsheet_config()
    if cfg is not None:
        for r in _fetch_gsheet_records_cached(cfg[0], cfg[1]):
            k = _record_dedup_key(r)
            if k not in seen:
                seen.add(k)
                merged.append(r)

    for r in _load_local_csv_records():
        k = _record_dedup_key(r)
        if k not in seen:
            seen.add(k)
            merged.append(r)

    merged.sort(key=lambda x: x.get("Timestamp", ""))
    return merged


def load_result_by_rid(rid):
    """依網址 ?rid= 還原測驗結果（支援本機 CSV 與 Google 試算表雲端還原，伺服器重啟也不失效）"""
    if not rid:
        return None
    for rec in reversed(load_all_records()):
        if (rec.get("RecordID") or "").strip() == rid:
            responses = {
                i + 1: (rec.get(f"Q{i + 1}") or "").strip()
                for i in range(25)
                if (rec.get(f"Q{i + 1}") or "").strip()
            }
            try:
                dur = float((rec.get("DurationSec") or "").strip() or 0.0)
            except ValueError:
                dur = 0.0
            return {
                "uname": rec.get("Name", ""),
                "uemail": rec.get("Email", ""),
                "responses": responses,
                "duration_sec": dur,
            }
    return None

# --- 開發者後台輔助函式 ---
def get_admin_key():
    try:
        key = str(st.secrets["admin"]["admin_key"]).strip()
        if key:
            return key
    except Exception:
        pass
    return "dev2026"


def get_option_label(q_dict, energy_code):
    for label, val in q_dict["opts"].items():
        if val == energy_code:
            return label
    return "（未作答）"

def _hex_to_rgb(hex_color):
    h = hex_color.lstrip('#')
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))

# --- PDF 專用白底雷達圖 ---
@st.cache_data(show_spinner=False)
def generate_radar_only_image(d_p, b_p, t_p, s_p):
    """生成白底商務版純雷達圖（供 PDF 第 1 頁嵌入）"""
    fig_r = plt.figure(figsize=(6.5, 6.5), facecolor='#ffffff')
    radar_ax = cast(PolarAxes, fig_r.add_axes((0.12, 0.12, 0.76, 0.76), polar=True, facecolor='#ffffff'))
    radar_ax.set_theta_zero_location('N')
    radar_ax.set_theta_direction(-1)

    angles = np.linspace(0, 2 * np.pi, 8, endpoint=False).tolist()
    r_data = [
        d_p, (d_p + b_p)/2, b_p, (b_p + t_p)/2,
        t_p, (t_p + s_p)/2, s_p, (s_p + d_p)/2
    ]
    angles += angles[:1]
    r_data += r_data[:1]
    radar_labels = ['創作者', '明星', '支持者', '媒合者', '商人', '積蓄者', '地主', '技師']
    max_v = max(r_data) * 1.2 if max(r_data) > 0 else 10

    for lvl in [0.2, 0.4, 0.6, 0.8, 1.0]:
        radar_ax.plot(angles, [max_v * lvl] * 9, '-', color='#cbd5e1', linewidth=0.9)
    for a in angles[:-1]:
        radar_ax.plot([a, a], [0, max_v], '--', color='#cbd5e1', linewidth=0.9)

    radar_ax.fill(angles, r_data, color='#2563eb', alpha=0.18)
    radar_ax.plot(angles, r_data, color='#2563eb', linewidth=2.5)
    radar_ax.scatter(angles[:-1], r_data[:-1], color='#f59e0b', s=55, zorder=5)
    for a in angles[:-1]:
        radar_ax.scatter([a], [max_v * 1.02], color='#f59e0b', s=45, zorder=5)

    radar_ax.set_ylim(0, max_v * 1.1)
    radar_ax.set_xticks(angles[:-1])
    radar_ax.set_xticklabels(radar_labels, fontsize=12, color='#1e293b',
                             fontfamily=CN_FONT_NAME, fontweight='bold')
    radar_ax.set_yticklabels([])
    radar_ax.spines['polar'].set_visible(False)
    radar_ax.grid(False)

    radar_ax.text(0, max_v * 0.55, '發電機', fontsize=11, color='#d97706',
                  ha='center', va='center', fontfamily=CN_FONT_NAME, fontweight='bold')
    radar_ax.text(np.pi/2, max_v * 0.55, '火焰', fontsize=11, color='#dc2626',
                  ha='center', va='center', fontfamily=CN_FONT_NAME, fontweight='bold')
    radar_ax.text(np.pi, max_v * 0.55, '節奏', fontsize=11, color='#7c3aed',
                  ha='center', va='center', fontfamily=CN_FONT_NAME, fontweight='bold')
    radar_ax.text(3*np.pi/2, max_v * 0.55, '鋼鐵', fontsize=11, color='#2563eb',
                  ha='center', va='center', fontfamily=CN_FONT_NAME, fontweight='bold')
    radar_ax.text(np.pi * 1.25, max_v * 0.35, '內傾', fontsize=10, color='#64748b',
                  ha='center', va='center', fontfamily=CN_FONT_NAME)
    radar_ax.text(np.pi * 0.75, max_v * 0.35, '外傾', fontsize=10, color='#64748b',
                  ha='center', va='center', fontfamily=CN_FONT_NAME)

    buf = io.BytesIO()
    fig_r.savefig(buf, format='png', dpi=160, bbox_inches='tight', facecolor='#ffffff', edgecolor='none')
    buf.seek(0)
    plt.close(fig_r)
    return buf.getvalue()

# --- PDF 生成函式（白底商務列印版・4 頁完整報告）---
@st.cache_data(show_spinner=False)
def create_pdf(name, profile_name, profile_data, scores, duration_text="", speed_label="", img_bytes=None, strategies=None, wealth_info=None):
    pdf = FPDF()
    pdf.set_margins(14, 12, 14)
    pdf.set_auto_page_break(auto=False)

    font_to_use = "Arial"
    if CN_FONT_PATH and os.path.exists(CN_FONT_PATH):
        try:
            pdf.add_font('chinese', '', CN_FONT_PATH)
            font_to_use = 'chinese'
            pdf.set_font('chinese', size=11)
        except Exception:
            pdf.set_font('Arial', size=11)
    else:
        pdf.set_font('Arial', size=11)

    if font_to_use != 'chinese':
        return None

    tr, tg, tb = _hex_to_rgb(profile_data.get("color", "#3b82f6"))
    total_pages = 4 if strategies else 3
    total = sum(scores.values()) or 1
    d_pct = round(scores["D"] / total * 100)
    b_pct = round(scores["B"] / total * 100)
    t_pct = round(scores["T"] / total * 100)
    s_pct = round(scores["S"] / total * 100)

    # ==================== 第 1 頁：總覽 + 雷達圖 ====================
    pdf.add_page()

    # 頂部主題色橫幅
    pdf.set_fill_color(tr, tg, tb)
    pdf.rect(14, 12, 182, 22, style="F")
    pdf.set_text_color(255, 255, 255)
    pdf.set_font(font_to_use, size=17)
    pdf.set_xy(18, 14)
    pdf.cell(100, 9, text="天賦能量圖譜｜個人分析報告")
    pdf.set_font(font_to_use, size=10)
    pdf.set_xy(18, 24)
    pdf.cell(85, 7, text=f"受測者：{name}")
    if duration_text:
        dur_str = f"作答耗時：{duration_text}（{speed_label}）" if speed_label else f"作答耗時：{duration_text}"
        pdf.set_xy(105, 24)
        pdf.cell(87, 7, text=dur_str, align="R")

    # 角色核心定位卡
    pdf.set_fill_color(248, 250, 252)
    pdf.set_draw_color(226, 232, 240)
    pdf.rect(14, 39, 182, 24, style="FD")
    pdf.set_fill_color(tr, tg, tb)
    pdf.rect(14, 39, 2.5, 24, style="F")
    pdf.set_text_color(tr, tg, tb)
    pdf.set_font(font_to_use, size=16)
    pdf.set_xy(20, 41)
    pdf.cell(170, 9, text=profile_name)
    pdf.set_text_color(51, 65, 85)
    pdf.set_font(font_to_use, size=10)
    pdf.set_xy(20, 51)
    pdf.multi_cell(172, 5.5, text=profile_data["desc"], new_x="LMARGIN", new_y="NEXT")

    # 四大能量卡片（4 欄並排 + 進度條）
    energies = [
        ("發電機 (Dynamo)", d_pct, scores["D"], (217, 119, 6)),
        ("火焰 (Blaze)", b_pct, scores["B"], (220, 38, 38)),
        ("節奏 (Tempo)", t_pct, scores["T"], (124, 58, 237)),
        ("鋼鐵 (Steel)", s_pct, scores["S"], (37, 99, 235)),
    ]
    card_w, gap, start_x, card_y = 43.0, 3.33, 14.0, 68.0
    for idx, (ename, epct, eraw, (er, eg, eb)) in enumerate(energies):
        cx = start_x + idx * (card_w + gap)
        pdf.set_fill_color(248, 250, 252)
        pdf.set_draw_color(226, 232, 240)
        pdf.rect(cx, card_y, card_w, 25, style="FD")
        pdf.set_text_color(er, eg, eb)
        pdf.set_font(font_to_use, size=9)
        pdf.set_xy(cx + 2, card_y + 2)
        pdf.cell(card_w - 4, 5, text=ename, align="C")
        pdf.set_text_color(15, 23, 42)
        pdf.set_font(font_to_use, size=14)
        pdf.set_xy(cx + 2, card_y + 8)
        pdf.cell(card_w - 4, 7, text=f"{epct}%", align="C")
        pdf.set_text_color(100, 116, 139)
        pdf.set_font(font_to_use, size=8)
        pdf.set_xy(cx + 2, card_y + 15)
        pdf.cell(card_w - 4, 4, text=f"({eraw}/{total} 題)", align="C")
        # 進度條底軌 + 填色
        bar_x, bar_y, bar_w = cx + 4, card_y + 20.5, card_w - 8
        pdf.set_fill_color(226, 232, 240)
        pdf.rect(bar_x, bar_y, bar_w, 2.2, style="F")
        pdf.set_fill_color(er, eg, eb)
        pdf.rect(bar_x, bar_y, max(1.0, bar_w * epct / 100.0), 2.2, style="F")

    # 八角雷達圖
    pdf.set_text_color(30, 41, 59)
    pdf.set_font(font_to_use, size=12)
    pdf.set_xy(14, 100)
    pdf.cell(182, 8, text="八維天賦能量雷達圖", align="C")
    if img_bytes is not None:
        pdf.image(io.BytesIO(img_bytes), x=35, y=110, w=140)

    # 第 1 頁頁尾
    pdf.set_text_color(148, 163, 184)
    pdf.set_font(font_to_use, size=9)
    pdf.set_xy(14, 282)
    pdf.cell(182, 5, text=f"天賦能量圖譜 · 個人分析報告 (1 / {total_pages})", align="C")

    # ==================== 第 2 頁：順流致富法則總結（完整書版）====================
    pdf.add_page()
    wi = wealth_info or {}
    p_num = str(wi.get("num") or "")
    freq_txt = str(wi.get("freq") or profile_data["freq"])
    action_txt = str(wi.get("action") or profile_data["action"])
    think_txt = str(wi.get("thinking") or profile_data["thinking"])
    wkey_txt = str(wi.get("wealth_key") or profile_data["wealth_flow"])
    sec_txt = str(wi.get("secondary") or "")
    str_txt = str(wi.get("strength") or profile_data["strength"])
    bld_txt = str(wi.get("blindspot") or profile_data["blindspot"])
    suc_txt = str(wi.get("success") or profile_data["success"])
    fai_txt = str(wi.get("failure") or profile_data["failure"])
    fam_txt = str(wi.get("role_models") or profile_data["famous"])

    # 頂部主題色橫幅
    banner_title = f"{p_num}  {profile_name} — 順流致富法則".strip()
    pdf.set_fill_color(tr, tg, tb)
    pdf.rect(14, 12, 182, 18, style="F")
    pdf.set_text_color(255, 255, 255)
    pdf.set_font(font_to_use, size=16)
    pdf.set_xy(18, 13.5)
    pdf.cell(174, 8, text=banner_title)
    pdf.set_font(font_to_use, size=9)
    pdf.set_xy(18, 22.5)
    pdf.cell(174, 5.5, text=f"受測者：{name}    ｜    主導頻率：{freq_txt}    ｜    財富創造關鍵：{wkey_txt}")

    # 1. 角色檔案卡（淡主題色框，整合總結表與定位）
    tint_rgb = tuple(int(255 - (255 - c) * 0.08) for c in (tr, tg, tb))
    y = 33.0
    pdf.set_fill_color(*tint_rgb)
    pdf.set_draw_color(tr, tg, tb)
    pdf.set_line_width(0.3)
    pdf.rect(14, y, 182, 26, style="FD")
    pdf.set_line_width(0.2)
    pdf.set_font(font_to_use, size=9)
    pdf.set_text_color(30, 41, 59)

    pdf.set_xy(18, y + 2.5)
    pdf.cell(56, 5.5, text=f"主導的財富頻率：{freq_txt}")
    pdf.set_xy(76, y + 2.5)
    pdf.cell(54, 5.5, text=f"行為傾向：{action_txt}")
    pdf.set_xy(132, y + 2.5)
    pdf.cell(60, 5.5, text=f"思維傾向：{think_txt}")

    pdf.set_xy(18, y + 9.8)
    pdf.cell(102, 5.5, text=f"財富創造關鍵：{wkey_txt}")
    pdf.set_xy(122, y + 9.8)
    pdf.cell(70, 5.5, text=f"次要類別：{sec_txt}" if sec_txt else f"最佳定位：{profile_data['best_role']}")

    pdf.set_xy(18, y + 17.2)
    pdf.cell(174, 5.5, text=f"最佳定位：{profile_data['best_role']}    ｜    適合發展：{profile_data['dev_area']}")

    # 自動選擇能塞進單頁的字級與行距（確保明星等長文也不溢出）
    y_start = 63.0
    col_w = 88.0

    def _count_lines(w: float, h: float, txt: str) -> int:
        lines = cast(list[str], pdf.multi_cell(w, h, text=txt, align="L", dry_run=True, output="LINES"))
        return len(lines)

    def _measure_p2(sz: int, l_h: float, gap: float) -> tuple[float, float, float, float, int, float]:
        pdf.set_font(font_to_use, size=sz)
        sl = _count_lines(col_w - 8, l_h, str_txt)
        bl = _count_lines(col_w - 8, l_h, bld_txt)
        bh = max(sl, bl) * l_h + 12.5

        def _card_h(txt: str) -> float:
            paras = [pp.strip() for pp in txt.split("\n") if pp.strip()]
            nl = sum(_count_lines(172, l_h, pp) for pp in paras)
            pg = max(0, len(paras) - 1) * 1.6
            return 10.5 + nl * l_h + pg + 2.5

        sh = _card_h(suc_txt)
        fh = _card_h(fai_txt)
        tl = _count_lines(174, l_h, f"團隊角色：{profile_data['team_role']}")
        fl = _count_lines(174, l_h, f"值得學習的代表人物：{fam_txt}")
        th = (tl + fl) * l_h + 12.5
        total_y = y_start + bh + gap + sh + gap + fh + gap + th
        return total_y, bh, sh, fh, tl, th

    p2_candidates: list[tuple[int, float, float]] = [(9, 4.75, 3.8), (8, 4.35, 3.1), (8, 4.1, 2.8)]
    b_sz, l_h, gap = p2_candidates[-1]
    _, box_h, _, _, t_lines, team_h = _measure_p2(b_sz, l_h, gap)
    for cand_sz, cand_lh, cand_gap in p2_candidates:
        res = _measure_p2(cand_sz, cand_lh, cand_gap)
        b_sz, l_h, gap = cand_sz, cand_lh, cand_gap
        _, box_h, _, _, t_lines, team_h = res
        if res[0] <= 278.0:
            break

    y = y_start

    # 2. 雙欄對比卡（核心優點 vs 潛在缺點）
    pdf.set_fill_color(240, 253, 244)
    pdf.set_draw_color(34, 197, 94)
    pdf.rect(14, y, col_w, box_h, style="FD")
    pdf.set_text_color(21, 128, 61)
    pdf.set_font(font_to_use, size=10)
    pdf.set_xy(18, y + 2.5)
    pdf.cell(col_w - 8, 5.5, text="核心優點")
    pdf.set_text_color(30, 41, 59)
    pdf.set_font(font_to_use, size=b_sz)
    pdf.set_xy(18, y + 9.2)
    pdf.multi_cell(col_w - 8, l_h, text=str_txt, align="L", new_x="LMARGIN", new_y="NEXT")

    rx = 14 + col_w + 6
    pdf.set_fill_color(254, 242, 242)
    pdf.set_draw_color(239, 68, 68)
    pdf.rect(rx, y, col_w, box_h, style="FD")
    pdf.set_text_color(185, 28, 28)
    pdf.set_font(font_to_use, size=10)
    pdf.set_xy(rx + 4, y + 2.5)
    pdf.cell(col_w - 8, 5.5, text="潛在缺點")
    pdf.set_text_color(30, 41, 59)
    pdf.set_font(font_to_use, size=b_sz)
    pdf.set_xy(rx + 4, y + 9.2)
    pdf.multi_cell(col_w - 8, l_h, text=bld_txt, align="L", new_x="LMARGIN", new_y="NEXT")

    y += box_h + gap

    # 3. 成功之道 & 失敗導因（完整書版，支援多段落）
    for title_txt, body_txt, accent, bg_c, brd_c in [
        ("成功之道", suc_txt, (37, 99, 235), (248, 250, 252), (226, 232, 240)),
        ("失敗導因", fai_txt, (217, 119, 6), (255, 251, 235), (253, 230, 138)),
    ]:
        paras = [pp.strip() for pp in body_txt.split("\n") if pp.strip()]
        pdf.set_font(font_to_use, size=b_sz)
        nl = sum(_count_lines(172, l_h, pp) for pp in paras)
        pg = max(0, len(paras) - 1) * 1.6
        ch = 10.5 + nl * l_h + pg + 2.5

        pdf.set_fill_color(*bg_c)
        pdf.set_draw_color(*brd_c)
        pdf.rect(14, y, 182, ch, style="FD")
        pdf.set_fill_color(*accent)
        pdf.rect(14, y, 2.2, ch, style="F")
        pdf.set_text_color(*accent)
        pdf.set_font(font_to_use, size=10)
        pdf.set_xy(20, y + 2.5)
        pdf.cell(172, 5.5, text=title_txt)
        cur_y = y + 9.2
        pdf.set_text_color(30, 41, 59)
        pdf.set_font(font_to_use, size=b_sz)
        for pidx, pp in enumerate(paras):
            pdf.set_xy(20, cur_y)
            pl = _count_lines(172, l_h, pp)
            pdf.multi_cell(172, l_h, text=pp, align="L", new_x="LMARGIN", new_y="NEXT")
            cur_y += pl * l_h + (1.6 if pidx < len(paras) - 1 else 0)
        y += ch + gap

    # 4. 團隊角色、代表人物與黃金鐵三角
    pdf.set_fill_color(241, 245, 249)
    pdf.set_draw_color(203, 213, 225)
    pdf.rect(14, y, 182, team_h, style="FD")
    pdf.set_fill_color(51, 65, 85)
    pdf.rect(14, y, 2.2, team_h, style="F")
    pdf.set_text_color(30, 41, 59)
    pdf.set_font(font_to_use, size=b_sz)
    pdf.set_xy(19, y + 2.5)
    pdf.multi_cell(174, l_h, text=f"團隊角色：{profile_data['team_role']}", align="L", new_x="LMARGIN", new_y="NEXT")
    pdf.set_xy(19, y + 2.5 + t_lines * l_h + 1.2)
    pdf.multi_cell(174, l_h, text=f"值得學習的代表人物：{fam_txt}", align="L", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(71, 85, 105)
    pdf.set_xy(19, y + team_h - 7.0)
    pdf.cell(174, 5.5, text=f"黃金鐵三角：{profile_data['triangle']}    ｜    相反屬性：{profile_data['opposite']}")

    # 第 2 頁頁尾
    pdf.set_text_color(148, 163, 184)
    pdf.set_font(font_to_use, size=9)
    pdf.set_xy(14, 282)
    pdf.cell(182, 5, text=f"天賦能量圖譜 · 個人分析報告 (2 / {total_pages})", align="C")

    # ==================== 第 3 頁：專屬順流致富六大策略 ====================
    if strategies:
        pdf.add_page()
        pdf.set_text_color(71, 85, 105)
        pdf.set_font(font_to_use, size=11)
        pdf.set_xy(14, 12)
        pdf.cell(182, 7, text=f"{name}｜{profile_name} — 順流致富六大策略")
        pdf.set_draw_color(tr, tg, tb)
        pdf.set_line_width(0.6)
        pdf.line(14, 20, 196, 20)
        pdf.set_line_width(0.2)

        p_short = profile_name.split(" ")[0]
        pdf.set_text_color(tr, tg, tb)
        pdf.set_font(font_to_use, size=13)
        pdf.set_xy(14, 23.5)
        pdf.cell(182, 7, text=f"{p_short}的順流致富策略（六大步驟）")

        sy = 33.0
        inner_x = 20.0
        inner_w = 172.0
        line_h = 4.95
        for st_item in strategies:
            paragraphs = [para.strip() for para in st_item["content"].split("\n") if para.strip()]
            pdf.set_font(font_to_use, size=9)
            n_lines = sum(_count_lines(inner_w, line_h, para) for para in paragraphs)
            para_gaps = max(0, len(paragraphs) - 1) * 2.0
            ch = 3.2 + 6.0 + 1.2 + n_lines * line_h + para_gaps + 3.8

            pdf.set_fill_color(248, 250, 252)
            pdf.set_draw_color(226, 232, 240)
            pdf.rect(14, sy, 182, ch, style="FD")
            pdf.set_fill_color(tr, tg, tb)
            pdf.rect(14, sy, 2.2, ch, style="F")

            pdf.set_text_color(tr, tg, tb)
            pdf.set_font(font_to_use, size=10)
            pdf.set_xy(inner_x, sy + 3.0)
            pdf.cell(inner_w, 6.0, text=st_item["title"])

            cur_y = sy + 10.2
            pdf.set_text_color(30, 41, 59)
            pdf.set_font(font_to_use, size=9)
            for idx, para in enumerate(paragraphs):
                pdf.set_xy(inner_x, cur_y)
                plines = _count_lines(inner_w, line_h, para)
                pdf.multi_cell(inner_w, line_h, text=para, align="L", new_x="LMARGIN", new_y="NEXT")
                cur_y += plines * line_h
                if idx < len(paragraphs) - 1:
                    cur_y += 2.0

            sy += ch + 3.2

        pdf.set_text_color(148, 163, 184)
        pdf.set_font(font_to_use, size=9)
        pdf.set_xy(14, 282)
        pdf.cell(182, 5, text=f"天賦能量圖譜 · 個人分析報告 (3 / {total_pages})", align="C")

    # ==================== 第 4 頁：附錄｜八大天賦與搭檔速查表 ====================
    pdf.add_page()
    pdf.set_text_color(71, 85, 105)
    pdf.set_font(font_to_use, size=11)
    pdf.set_xy(14, 12)
    pdf.cell(182, 7, text=f"{name}｜附錄：八大天賦與搭檔速查表")
    pdf.set_draw_color(tr, tg, tb)
    pdf.set_line_width(0.6)
    pdf.line(14, 20, 196, 20)
    pdf.set_line_width(0.2)

    pdf.set_text_color(71, 85, 105)
    pdf.set_font(font_to_use, size=9)
    pdf.set_xy(14, 23)
    pdf.cell(182, 6, text=f"對照你的「黃金鐵三角（{profile_data['triangle']}）」與相反屬性，快速掌握團隊互補與合作切入點。")

    # 表頭
    col_ws = [32.0, 34.0, 90.0, 26.0]  # sum = 182
    col_titles = ["天賦角色", "頻率 / 定位", "核心特質與財富關鍵", "與你的關係"]
    ty = 32.0
    pdf.set_fill_color(30, 41, 59)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font(font_to_use, size=9)
    tx = 14.0
    for cw, ct in zip(col_ws, col_titles):
        pdf.rect(tx, ty, cw, 8.5, style="F")
        pdf.set_xy(tx + 2, ty)
        pdf.cell(cw - 4, 8.5, text=ct, align="L")
        tx += cw
    ty += 8.5

    triangle_names = [t.strip() for t in profile_data["triangle"].split("、")]
    opp_txt = profile_data["opposite"]
    row_h = 29.0
    for r_idx, (p_key, p_item) in enumerate(profile_details.items()):
        p_zh = p_key.split(" ")[0]
        p_en = p_key.split("(")[1].rstrip(")") if "(" in p_key else ""
        pr, pg, pb = _hex_to_rgb(p_item["color"])

        # 判斷與受測者的關係
        is_self = (p_key == profile_name)
        is_partner = (not is_self) and (p_zh in triangle_names)
        is_opp = (not is_self) and (
            (p_zh in opp_txt)
            or ("發電機" in opp_txt and p_item["freq"] == "發電機")
            or ("火焰" in opp_txt and p_item["freq"] == "火焰")
            or ("節奏" in opp_txt and p_item["freq"] == "節奏")
            or ("鋼鐵" in opp_txt and p_item["freq"] == "鋼鐵")
        )

        if is_self:
            bg_c = tint_rgb
            rel_label = "你的角色"
            rel_rgb = (tr, tg, tb)
        elif is_partner:
            bg_c = (255, 251, 235)
            rel_label = "黃金鐵三角"
            rel_rgb = (217, 119, 6)
        elif is_opp:
            bg_c = (254, 242, 242)
            rel_label = "相反屬性"
            rel_rgb = (185, 28, 28)
        else:
            bg_c = (248, 250, 252) if r_idx % 2 == 0 else (255, 255, 255)
            rel_label = "一般互補"
            rel_rgb = (100, 116, 139)

        pdf.set_fill_color(*bg_c)
        pdf.set_draw_color(226, 232, 240)
        pdf.rect(14, ty, 182, row_h, style="FD")
        pdf.set_fill_color(*((tr, tg, tb) if is_self else (pr, pg, pb)))
        pdf.rect(14, ty, 2.5 if is_self else 1.8, row_h, style="F")

        cx = 14.0
        # Col 0: 天賦角色
        pdf.set_text_color(pr, pg, pb)
        pdf.set_font(font_to_use, size=10)
        pdf.set_xy(cx + 3.5, ty + 7.5)
        pdf.cell(col_ws[0] - 4, 5.5, text=p_zh)
        pdf.set_text_color(100, 116, 139)
        pdf.set_font(font_to_use, size=8)
        pdf.set_xy(cx + 3.5, ty + 14.0)
        pdf.cell(col_ws[0] - 4, 4.5, text=p_en)
        cx += col_ws[0]

        # Col 1: 頻率 / 定位
        pdf.set_text_color(30, 41, 59)
        pdf.set_font(font_to_use, size=9)
        pdf.set_xy(cx + 2, ty + 7.0)
        pdf.cell(col_ws[1] - 3, 5.0, text=p_item["freq"])
        pdf.set_text_color(71, 85, 105)
        pdf.set_font(font_to_use, size=8)
        pdf.set_xy(cx + 2, ty + 13.5)
        pdf.multi_cell(col_ws[1] - 3, 4.2, text=p_item["best_role"], align="L", new_x="LMARGIN", new_y="NEXT")
        cx += col_ws[1]

        # Col 2: 核心特質與財富關鍵
        pdf.set_text_color(15, 23, 42)
        pdf.set_font(font_to_use, size=9)
        pdf.set_xy(cx + 2, ty + 3.0)
        pdf.cell(col_ws[2] - 4, 4.8, text=f"財富之流：{p_item['wealth_flow']}")
        pdf.set_text_color(51, 65, 85)
        pdf.set_font(font_to_use, size=8)
        pdf.set_xy(cx + 2, ty + 9.0)
        pdf.multi_cell(col_ws[2] - 4, 4.2, text=p_item["desc"], align="L", new_x="LMARGIN", new_y="NEXT")
        cx += col_ws[2]

        # Col 3: 與你的關係
        pdf.set_text_color(*rel_rgb)
        pdf.set_font(font_to_use, size=9 if (is_self or is_partner) else 8)
        pdf.set_xy(cx + 1, ty)
        pdf.cell(col_ws[3] - 2, row_h, text=rel_label, align="C")

        ty += row_h

    pdf.set_text_color(148, 163, 184)
    pdf.set_font(font_to_use, size=9)
    pdf.set_xy(14, 282)
    pdf.cell(182, 5, text=f"天賦能量圖譜 · 個人分析報告 ({total_pages} / {total_pages})", align="C")

    out = pdf.output()
    return out.encode("latin-1") if isinstance(out, str) else bytes(out)

# --- 截圖快取函式 ---
@st.cache_data(show_spinner=False)
def generate_result_image(uname, p_short, d_p, b_p, t_p, s_p, duration_text="", speed_label=""):
    """生成包含所有資訊的結果圖片"""
    fig_img, axes = plt.subplots(2, 1, figsize=(10, 14), 
                                  gridspec_kw={'height_ratios': [1.8, 8]},
                                  facecolor='#0f172a')
    
    # 上半部：資訊區
    ax_info = axes[0]
    ax_info.set_facecolor('#0f172a')
    ax_info.axis('off')
    ax_info.set_xlim(0, 10)
    ax_info.set_ylim(0, 3)
    
    # 姓名
    ax_info.text(0.3, 2.5, '姓名：', fontsize=16, color='#94a3b8',
                 fontfamily=CN_FONT_NAME, fontweight='bold', va='center')
    ax_info.add_patch(plt.Rectangle((1.8, 2.25), 3, 0.55, facecolor='#334155', 
                                     edgecolor='none', transform=ax_info.transData))
    ax_info.text(2.0, 2.5, uname, fontsize=16, color='#60a5fa',
                 fontfamily=CN_FONT_NAME, va='center')
    
    # 主要類別
    ax_info.text(0.3, 1.8, '主要類別：', fontsize=16, color='#94a3b8',
                 fontfamily=CN_FONT_NAME, fontweight='bold', va='center')
    ax_info.add_patch(plt.Rectangle((2.5, 1.55), 2.5, 0.55, facecolor='#334155',
                                     edgecolor='none', transform=ax_info.transData))
    ax_info.text(2.7, 1.8, p_short, fontsize=16, color='#60a5fa',
                 fontfamily=CN_FONT_NAME, va='center')

    # 右上：作答耗時 & 決策風格
    if duration_text:
        ax_info.text(5.4, 2.5, '作答耗時：', fontsize=14, color='#94a3b8',
                     fontfamily=CN_FONT_NAME, fontweight='bold', va='center')
        ax_info.add_patch(plt.Rectangle((7.3, 2.25), 2.4, 0.55, facecolor='#334155',
                                         edgecolor='none', transform=ax_info.transData))
        ax_info.text(7.45, 2.5, duration_text, fontsize=14, color='#e2e8f0',
                     fontfamily=CN_FONT_NAME, va='center')
    if speed_label:
        ax_info.text(5.4, 1.8, '決策風格：', fontsize=14, color='#94a3b8',
                     fontfamily=CN_FONT_NAME, fontweight='bold', va='center')
        ax_info.add_patch(plt.Rectangle((7.3, 1.55), 2.4, 0.55, facecolor='#334155',
                                         edgecolor='none', transform=ax_info.transData))
        ax_info.text(7.45, 1.8, speed_label, fontsize=14, color='#fbbf24',
                     fontfamily=CN_FONT_NAME, va='center')
    
    # 標題列
    ax_info.add_patch(plt.Rectangle((0, 0.8), 10, 0.6, facecolor='#1e3a8a',
                                     edgecolor='none', transform=ax_info.transData))
    ax_info.text(5, 1.1, '我的天賦能量圖譜', fontsize=20, color='white',
                 fontfamily=CN_FONT_NAME, fontweight='bold',
                 ha='center', va='center')
    
    # 能量百分比列
    ax_info.add_patch(plt.Rectangle((0, 0.2), 10, 0.55, facecolor='#1e293b',
                                     edgecolor='none', transform=ax_info.transData))
    energy_labels = [
        (1.25, f'發電機：{d_p}%', '#fbbf24'),
        (3.75, f'火焰：{b_p}%', '#f87171'),
        (6.25, f'節奏：{t_p}%', '#a78bfa'),
        (8.75, f'鋼鐵：{s_p}%', '#60a5fa'),
    ]
    for ex, etxt, ecol in energy_labels:
        ax_info.text(ex, 0.47, etxt, fontsize=13, color=ecol,
                     fontfamily=CN_FONT_NAME, fontweight='bold', ha='center', va='center')
    
    # 下半部：雷達圖
    ax_radar = axes[1]
    ax_radar.set_facecolor('#0f172a')
    
    # 用極座標重繪雷達圖 (八角色)
    ax_radar.axis('off')
    radar_ax = cast(PolarAxes, fig_img.add_axes((0.1, 0.05, 0.8, 0.6), polar=True, facecolor='#0f172a'))
    radar_ax.set_theta_zero_location('N')   # 0度在上方
    radar_ax.set_theta_direction(-1)         # 順時針
    
    angles = np.linspace(0, 2 * np.pi, 8, endpoint=False).tolist()
    r_data = [
        d_p, (d_p + b_p)/2, b_p, (b_p + t_p)/2,
        t_p, (t_p + s_p)/2, s_p, (s_p + d_p)/2
    ]
    angles += angles[:1]
    r_data += r_data[:1]
    
    radar_labels = ['創作者', '明星', '支持者', '媒合者', '商人', '積蓄者', '地主', '技師']
    
    max_v = max(r_data) * 1.2 if max(r_data) > 0 else 10
    
    # 網格
    for lvl in [0.2, 0.4, 0.6, 0.8, 1.0]:
        grid_r = [max_v * lvl] * 9
        grid_a = angles
        radar_ax.plot(grid_a, grid_r, '-', color='#94a3b8', linewidth=0.8)
    
    # 放射線
    for a in angles[:-1]:
        radar_ax.plot([a, a], [0, max_v], '--', color='#94a3b8', linewidth=0.8)
    
    # 數據
    radar_ax.fill(angles, r_data, color='#2563eb', alpha=0.15)
    radar_ax.plot(angles, r_data, color='#2563eb', linewidth=2.5)
    radar_ax.scatter(angles[:-1], r_data[:-1], color='#fbbf24', s=60, zorder=5)
    
    # 外圍黃色圓點
    for a in angles[:-1]:
        radar_ax.scatter([a], [max_v * 1.02], color='#fbbf24', s=50, zorder=5)
    
    radar_ax.set_ylim(0, max_v * 1.1)
    radar_ax.set_xticks(angles[:-1])
    radar_ax.set_xticklabels(radar_labels, fontsize=12, color='#e2e8f0',
                             fontfamily=CN_FONT_NAME, fontweight='bold')
    radar_ax.set_yticklabels([])
    radar_ax.spines['polar'].set_visible(False)
    radar_ax.grid(False)
    
    # 四大能量標籤 (順時針: 上=發電機, 右=火焰, 下=節奏, 左=鋼鐵)
    radar_ax.text(0, max_v * 0.55, '發電機', fontsize=11, color='#fbbf24',
                  ha='center', va='center', fontfamily=CN_FONT_NAME, fontweight='bold')
    radar_ax.text(np.pi/2, max_v * 0.55, '火焰', fontsize=11, color='#f87171',
                  ha='center', va='center', fontfamily=CN_FONT_NAME, fontweight='bold')
    radar_ax.text(np.pi, max_v * 0.55, '節奏', fontsize=11, color='#a78bfa',
                  ha='center', va='center', fontfamily=CN_FONT_NAME, fontweight='bold')
    radar_ax.text(3*np.pi/2, max_v * 0.55, '鋼鐵', fontsize=11, color='#60a5fa',
                  ha='center', va='center', fontfamily=CN_FONT_NAME, fontweight='bold')
    # 內傾/外傾
    radar_ax.text(np.pi * 1.25, max_v * 0.35, '內傾', fontsize=10, color='#94a3b8',
                  ha='center', va='center', fontfamily=CN_FONT_NAME)
    radar_ax.text(np.pi * 0.75, max_v * 0.35, '外傾', fontsize=10, color='#94a3b8',
                  ha='center', va='center', fontfamily=CN_FONT_NAME)
    
    plt.subplots_adjust(hspace=0.05)
    
    buf = io.BytesIO()
    fig_img.savefig(buf, format='png', dpi=150, bbox_inches='tight',
                    facecolor='#0f172a', edgecolor='none')
    buf.seek(0)
    plt.close(fig_img)
    return buf.getvalue()

# 1. 設置頁面配置
st.set_page_config(page_title="天賦能量圖譜", page_icon="📈", layout="centered")

# 2. 自定義樣式
st.markdown("""
<style>
    /* 全域深色背景 */
    .stApp {
        background-color: #0f172a; /* Slate 900 */
        color: #f8fafc; /* Slate 50 */
    }
    
    /* 標題與文字 */
    h1, h2, h3 {
        color: #f8fafc !important;
        font-family: "Microsoft JhengHei", "Noto Sans TC", sans-serif;
    }
    .stMarkdown p {
        font-size: 1.05rem;
    }
    .stWarning {
        color: #fca5a5 !important;
    }
    
    /* 進度條樣式 */
    .stProgress > div > div > div > div {
        background-image: linear-gradient(to right, #3b82f6 0%, #8b5cf6 100%);
    }

    /* 問題容器 */
    .q-container {
        background-color: #1e293b;
        padding: 30px;
        border-radius: 16px;
        border: 1px solid #334155;
        border-bottom: 4px solid #3b82f6; /* Blue 500 */
        box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.3);
        margin-bottom: 30px;
    }

    /* 結果頁標頭 */
    .result-header {
        background: linear-gradient(135deg, #1e3a8a 0%, #1e40af 100%); /* Blue 900 -> 800 */
        color: white;
        padding: 24px;
        border-radius: 16px 16px 0 0;
        text-align: center;
        font-size: 2em;
        font-weight: bold;
        letter-spacing: 1px;
        border-bottom: 1px solid #1e3a8a;
    }

    /* 統計數據區塊 */
    .result-stats {
        display: flex;
        flex-wrap: wrap;
        justify-content: center;
        gap: 15px;
        background-color: #1e293b;
        padding: 20px;
        border-radius: 0 0 16px 16px;
        box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.3);
        margin-bottom: 30px;
        border: 1px solid #334155;
        border-top: none;
    }
    .stat-item {
        flex: 1 1 20%; /* 每行大約 4-5 個 */
        min-width: 100px;
        text-align: center;
        font-size: 1.4em;
        font-weight: bold;
        color: #cbd5e1;
        width: 25%; 
        border-right: 1px solid #475569;
    }
    .stat-item:last-child { border-right: none; }

    /* 按鈕樣式：區分 primary (主行動/已選) 與 secondary (選項卡片/次要) */
    .stButton > button[data-testid="stBaseButton-primary"],
    .stButton > button[kind="primary"],
    .stFormSubmitButton > button,
    .stDownloadButton > button {
        background-color: #3b82f6 !important; /* Blue 500 */
        color: white !important;
        border-radius: 10px;
        padding: 0.75rem 1.2rem;
        border: 1px solid #60a5fa !important;
        font-weight: bold;
        transition: all 0.2s ease;
    }
    .stButton > button[data-testid="stBaseButton-primary"]:hover,
    .stButton > button[kind="primary"]:hover,
    .stFormSubmitButton > button:hover,
    .stDownloadButton > button:hover {
        background-color: #2563eb !important; /* Blue 600 */
    }
    .stButton > button[data-testid="stBaseButton-secondary"],
    .stButton > button[kind="secondary"] {
        background-color: #1e293b !important; /* Slate 800 */
        color: #f8fafc !important;
        border-radius: 10px;
        padding: 0.8rem 1.2rem;
        border: 1px solid #334155 !important;
        font-weight: 500;
        transition: all 0.2s ease;
    }
    .stButton > button[data-testid="stBaseButton-secondary"]:hover,
    .stButton > button[kind="secondary"]:hover {
        background-color: #334155 !important; /* Slate 700 */
        border-color: #3b82f6 !important;
        transform: translateY(-1px);
    }
    /* 測驗選項按鈕：純文字靠左對齊，操作按鈕維持置中 */
    div[class*="st-key-opt_"] button,
    div[class*="st-key-opt_"] button > div,
    div[class*="st-key-opt_"] button span {
        justify-content: flex-start !important;
        text-align: left !important;
    }
    div[class*="st-key-opt_"] button {
        padding-left: 1.4rem !important;
    }
    div[class*="st-key-opt_"] button [data-testid="stMarkdownContainer"],
    div[class*="st-key-opt_"] button p {
        width: 100% !important;
        text-align: left !important;
    }

    /* 專業天賦報告卡佈局 */
    .report-card {
        display: flex;
        flex-direction: row;
        gap: 20px;
        background-color: #0f172a;
        padding: 2px;
        border-radius: 20px;
        color: #f8fafc;
        font-family: "Microsoft JhengHei", "Noto Sans TC", sans-serif;
    }
    .card-left {
        flex: 1;
        display: flex;
        flex-direction: column;
        align-items: center;
        text-align: center;
        gap: 15px;
    }
    .card-right {
        flex: 2;
        background-color: #1e293b;
        border: 4px solid #fbbf24;
        border-radius: 25px;
        padding: 25px;
        display: flex;
        flex-direction: column;
        gap: 15px;
        line-height: 1.6;
    }
    .profile-icon-box {
        width: 180px;
        height: 180px;
        background: linear-gradient(135deg, #1e293b 0%, #334155 100%);
        border-radius: 30px;
        display: flex;
        align-items: center;
        justify-content: center;
        font-size: 100px;
        box-shadow: 0 10px 25px rgba(0,0,0,0.5);
        border: 2px solid #475569;
    }
    .profile-name-main {
        font-size: 48px;
        font-weight: 900;
        color: #f8fafc;
        margin: 5px 0;
        text-shadow: 2px 2px 4px rgba(0,0,0,0.5);
    }
    .info-box-yellow {
        background-color: #1e293b;
        border: 2px solid #fbbf24;
        border-radius: 20px;
        padding: 10px 15px;
        width: 100%;
        text-align: left;
        font-size: 18px;
    }
    .info-box-yellow span {
        color: #fbbf24;
        font-weight: bold;
    }
    .best-role-title {
        font-size: 28px;
        font-weight: bold;
        color: #f8fafc;
        margin: 10px 0;
    }
    .dev-area-box {
        background-color: #1e293b;
        border: 2.5px solid #fbbf24;
        border-radius: 15px;
        padding: 10px;
        width: 100%;
        text-align: left;
    }
    .dev-area-label {
        color: #fbbf24;
        font-weight: bold;
        margin-bottom: 5px;
    }
    .dev-area-content {
        font-size: 18px;
    }
    .content-section {
        margin-bottom: 10px;
    }
    .content-label {
        font-size: 22px;
        font-weight: bold;
        color: #f8fafc;
    }
    .content-value {
        font-size: 20px;
        color: #e2e8f0;
    }

    /* st.code 深色適應 (避免白底白字) */
    [data-testid="stCode"],
    [data-testid="stCode"] pre,
    [data-testid="stCode"] code {
        background-color: #1e293b !important;
        color: #e2e8f0 !important;
    }
    [data-testid="stCode"] {
        border: 1px solid #334155 !important;
        border-radius: 10px !important;
    }

    /* 手機適應 */
    @media (max-width: 768px) {
        .report-card { flex-direction: column; }
        .result-stats {
            display: grid;
            grid-template-columns: repeat(2, 1fr);
            gap: 12px;
        }
        .stat-item {
            width: 100%;
            border-right: none;
            font-size: 1.15em;
        }
        .profile-name-main { font-size: 32px; }
        .content-label { font-size: 18px; }
        .content-value { font-size: 16px; }
    }
</style>
""", unsafe_allow_html=True)

# 3. 定義模型與完整 25 題庫 (加入 Emoji)
questions: list[QuestionItem] = [
    {"id": 1, "q": "朋友覺得你比較像哪一種人？", "opts": {"鬼點子特別多": "D", "很好聊、好相處": "B", "很穩、很能感受現場氣氛": "T", "很注重細節流程": "S"}},
    {"id": 2, "q": "你希望給別人的印象是？", "opts": {"很有影響力、有人緣": "B", "很穩重、值得託付": "T", "很特別、跟別人不一樣": "D", "很專業、不出錯": "S"}}, 
    {"id": 3, "q": "哪種狀況讓你覺得最爽？", "opts": {"事情都在掌握之中，沒意外": "S", "想到一個超棒的新點子": "D", "被大家喜歡和稱讚": "B", "感覺到自己抓對了時機點": "T"}},
    {"id": 4, "q": "當一個專案剛開始，你最想搶著做什麼？", "opts": {"畫大餅、定方向": "D", "找人聊、喬事情": "B", "盯進度、顧好大家": "T", "訂SOP、建立規則": "S"}},
    {"id": 5, "q": "在聚會場合中，通常你是？", "opts": {"一直丟出奇思妙想、新話題的人": "D", "到處找人聊天、炒熱氣氛的人": "B", "幫忙處理訂位、點餐、分帳的人": "S", "冷靜觀察全場，總能抓對時機接話或轉場的人": "T"}},
    {"id": 6, "q": "當計畫趕不上變化，場面一片混亂時，你會...？", "opts": {"先暫停動作，釐清數據跟流程哪裡出錯！": "S", "山不轉路轉，立馬想個新招來應對！": "D", "先找人討論，大家一起想辦法我不孤單！": "B", "先停下來看清局勢，慢慢來比較快！": "T"}},
    {"id": 7, "q": "你的朋友可能會抱怨你什麼？", "opts": {"太害羞、不愛說話": "S", "總是三分鐘熱度": "D", "想太多、猶豫不決": "T", "太愛聊天、講話常離題": "B"}},
    {"id": 8, "q": "要做重大決定時，你通常會？", "opts": {"問朋友意見": "B", "看大環境或別人都怎麼做": "T", "列優缺點分析表": "S", "憑直覺衝了": "D"}},
    {"id": 9, "q": "你最怕別人覺得你是？", "opts": {"一成不變、沒創意": "D", "急性子、沒看清局勢就亂衝": "T", "難搞、沒人緣": "B", "粗心大意、做事沒章法": "S"}},
    {"id": 10, "q": "如果要創業，你對哪種生意有興趣？", "opts": {"買低賣高的貿易生意": "T", "有標準流程的連鎖加盟": "S", "改變世界的新創公司": "D", "可以一直接觸人群的服務業": "B"}},
    {"id": 11, "q": "如果專案裡你只能負責一件事，你選？", "opts": {"構思策略與方向": "D", "顧好進度與團隊節奏": "T", "把細節管好、訂出固定流程": "S", "對外溝通、談合作": "B"}},
    {"id": 12, "q": "團隊裡你是什麼角色？", "opts": {"細節把關者 (看數據與流程)": "S", "點子王 (負責想Idea)": "D", "公關發言人 (負責對外講話)": "B", "控場協調者 (盯進度、抓時機)": "T"}},
    {"id": 13, "q": "別人最常找你幫什麼忙？", "opts": {"幫忙介紹人脈": "B", "幫忙判斷時機、給實際建議": "T", "幫忙想點子": "D", "幫忙整理資料、檢查細節": "S"}},
    {"id": 14, "q": "你覺得你最強的能力是？", "opts": {"把複雜的事情標準化": "S", "把不同的人連結在一起": "B", "感受現場、抓準時機": "T", "無中生有的創造力": "D"}},
    {"id": 15, "q": "團隊發生什麼事會讓你最崩潰？", "opts": {"大家吵架、氣氛很僵": "B", "做事沒規矩、亂七八糟": "S", "一成不變、毫無進展": "D", "被逼著倉促決定、沒時間消化": "T"}},
    {"id": 16, "q": "你最討厭遇到什麼？", "opts": {"突然跑來的不速之客": "S", "每天做一樣的例行公事": "D", "冷場、沒人理你": "B", "還沒準備好就被推上場": "T"}},
    {"id": 17, "q": "你覺得自己天生自帶的「外掛」是什麼？", "opts": {"超強邏輯與整理術，再亂都能理出頭緒": "S", "源源不絕的創意，大腦停不下來": "D", "超強感染力，能瞬間跟陌生人變熟": "B", "敏銳的感受力，總能察覺苗頭對不對": "T"}},
    # 反向題：用「對立能量」計分（同 Q22）：D↔T、B↔S
    {"id": 18, "q": "你覺得自己做什麼最弱？", "opts": {"把事情整理出固定流程": "B", "看清市場趨勢": "D", "想新點子": "T", "跟人打交道": "S"}},
    {"id": 19, "q": "什麼事情讓你最有成就感？", "opts": {"當我把複雜流程整理得井井有條時": "S", "當我想出別人想不到的新點子時": "D", "當我搞定這世界上最難搞的人時": "B", "當我精準預測到下一步會發生什麼時": "T"}},
    {"id": 20, "q": "你最受不了哪種人？", "opts": {"做事隨便、沒邏輯的人": "S", "腦袋僵化、講不聽的人": "D", "冷漠、不理人的人": "B", "一直催我、給壓力的人": "T"}},
    {"id": 21, "q": "在團隊或朋友圈中，大家公認你是...？", "opts": {"行走的百科全書，找資料問你就對了": "S", "天馬行空的夢想家，總有新奇想法": "D", "團隊的開心果，有你在就不冷場": "B", "最穩定的靠山，交給你就是安心": "T"}},
    {"id": 22, "q": "朋友絕對「不會」用哪個詞來形容你？", "opts": {"很嚴謹、做事一板一眼": "B", "很嗨、人來瘋": "S", "很穩重、按部就班": "D", "很有創意、鬼點子很多": "T"}},
    {"id": 23, "q": "你最擅長？", "opts": {"跟人相處": "B", "抓對時機": "T", "整理流程": "S", "想新點子": "D"}},
    {"id": 24, "q": "當一切都不順利時，你通常會告訴自己？", "opts": {"冷靜下來，找出哪裡出錯修正就好！": "S", "換個方法試試看，一定有別的路！": "D", "沒關係，找大家一起幫忙就能過關！": "B", "只要撐下去，情況一定會好轉的！": "T"}},
    {"id": 25, "q": "專案結束後，你最享受什麼？", "opts": {"開慶功宴": "B", "看到努力真的落地、獲得實際回饋": "T", "看到成果數據與資料都清楚歸檔": "S", "馬上開始下一個新專案": "D"}}
]

profile_details = {
    "創作者 (Creator)": {
        "freq": "發電機", "color": "#fbbf24",
        "thinking": "直覺", "action": "內傾/外傾",
        "best_role": "最佳產品開發者",
        "dev_area": "創意開發、產品設計、專案發想、目標設定",
        "wealth_flow": "創造更好的產品",
        "team_role": "發想創意、發想新的問題解決方式、大局思考、策略發想。",
        "desc": "你喜歡開創事物，但不太擅長把事情做完。你的成功就在於『創造』本身。",
        "strength": "樂觀、激勵、有遠見、有創造力、能鼓舞別人、可同時處理多個任務、很快創造出績效、擅長開創新事物。",
        "blindspot": "對時機的敏感度較差、缺乏耐心、過度樂觀、容易分心、不擅長把事情完成。",
        "success": "能自由創作、以及有團隊協助關照細節的就能有極為優異的表現。",
        "failure": "試圖掌控太多事情、以為靠自己就可以做所有的事，跑太快，常把團隊成員搞得筋疲力竭。",
        "famous": "史蒂夫·賈伯斯、理雅·布蘭森、比爾·蓋茲、貝多芬、愛迪生。",
        "opposite": "節奏型天才",
        "triangle": "創作者、支持者、積蓄者"
    },
    "明星 (Star)": {
        "freq": "發電機/火焰", "color": "#FF9800",
        "thinking": "直覺", "action": "外傾",
        "best_role": "最佳品牌推廣者",
        "dev_area": "品牌行銷、社交演說、產品演示、公關與形象",
        "wealth_flow": "創造獨特的品牌",
        "team_role": "可發揮創意的專案、大方向的思考規劃、專案的推廣，透過對話與討論來學習、透過辯論與表演進行溝通。",
        "desc": "最擅長建立個人品牌。透過亮眼的表現來獲得認同並引領方向。",
        "strength": "活躍、精力十足、在意形象、思考敏捷、引人注目、反應快。",
        "blindspot": "容易傲慢引發爭議、自我意識強、不輕易聽信別人、花錢很快。",
        "success": "自由發揮並發展自己的個性與品牌，且有一個團隊來協助會有最傑出的表現。",
        "failure": "勉強自己做太多事情，過度自信，過度接觸人，忽略價值在自己而非產品且沒有尋求合作。",
        "famous": "歐普拉、安東尼·羅賓、瑪麗蓮·夢露、麥可傑克遜。",
        "opposite": "積蓄者",
        "triangle": "明星、媒合者、地主"
    },
    "支持者 (Supporter)": {
        "freq": "火焰", "color": "#f87171",
        "thinking": "直覺/感官", "action": "外傾",
        "best_role": "最佳團隊領導者",
        "dev_area": "團隊建立、激勵管理、客戶關係、溝通協調",
        "wealth_flow": "領導團隊",
        "team_role": "把團隊組織起來、跟人互動、激勵、溝通。",
        "desc": "你喜歡跟人相處，但也非常容易分心。你的成功在於領導並解決『誰』的問題。",
        "strength": "重視關係、很能為人建立信心、善於領導與跟隨、高忠誠。",
        "blindspot": "對數字或細節沒有耐心，且通常一獨處就坐立不安。他們容易分心、喜歡閒聊。",
        "success": "找到一個能認同的構想去發揮，建立團隊忠誠度，將創意及計算問題交由他人，只負責領導團隊就會勝出。",
        "failure": "需要找到可以發光發熱的空間，如果沒有將會一直停滯不前。",
        "famous": "史蒂夫·包默、比爾·柯林頓、傑克·威爾許、艾倫·狄珍妮。",
        "opposite": "鋼鐵型天才",
        "triangle": "支持者、商人、技師"
    },
    "媒合者 (Deal Maker)": {
        "freq": "火焰/節奏", "color": "#E91E63",
        "thinking": "感官", "action": "外傾",
        "best_role": "最佳資源整合者",
        "dev_area": "業務開發、資源媒合、談判協商、通路經營",
        "wealth_flow": "把人搓合在一起",
        "team_role": "對外尋找資源、一對一談話、溝通，照顧每一個人。",
        "desc": "最擅長在對的時間點將對的人湊在一起，從中創造價值。",
        "strength": "外向、有趣、好相處、善交際、交談間容易創造機會。",
        "blindspot": "自己定位容易模糊，常試圖讓每個人開心，容易錯失機會。",
        "success": "自由的去建立人脈，找到一個自己可以主宰的利基點，透過這樣的方式自動把交易吸引過來。",
        "failure": "太忙著建立人脈，等建立了關係才發現自己還在局外；因經常幫忙別人，而忽略了自己的團隊與自己的利潤。",
        "famous": "唐納·川普、魯柏·梅鐸。",
        "opposite": "技師",
        "triangle": "媒合者、積蓄者、創作者"
    },
    "商人 (Trader)": {
        "freq": "節奏", "color": "#a78bfa",
        "thinking": "感官", "action": "內傾/外傾",
        "best_role": "最佳時機掌控者",
        "dev_area": "市場交易、低買高賣、行情觀察、現狀分析",
        "wealth_flow": "買低賣高",
        "team_role": "把團隊成員凝聚在一起、維持公平、監管活動狀況與進度、注意時間進度、維持團隊腳踏實地，並讓顧客開心。",
        "desc": "你腳踏實地，但常迷失於活動中。擅長回答與『何時(When)』相關的問題。",
        "strength": "靠感覺、有洞察力、務實、常能觀察他人漏失的事項。",
        "blindspot": "過度務實，太過重視當下而犧牲未來。",
        "success": "從別人身上取得線索，並在腦力激盪後積極投入的行動中最能發揮潛力，而且要實際去做，能靈機應變。",
        "failure": "能同時從事多項任務，但如果因此能力而去處理創作、行政管理或簡報之類，那就會因工作過量而下沉。",
        "famous": "喬治·索羅斯、甘地、曼德拉、德蕾莎修女、華倫·巴菲特。",
        "opposite": "發電機型天才",
        "triangle": "商人、地主、明星"
    },
    "積蓄者 (Accumulator)": {
        "freq": "節奏/鋼鐵", "color": "#673AB7",
        "thinking": "感官", "action": "內傾",
        "best_role": "最佳專案管理者",
        "dev_area": "專案管理、研究、市調、計算、組織事務",
        "wealth_flow": "累積會增值的資產",
        "team_role": "確保按時完成、確保團隊獲得最新的資訊、把事做更好的透過觀察與度量來學習、透過資料與報表來進行溝通。",
        "desc": "最擅長收集並守住財富。透過可靠的長期持有與風險管理獲勝。",
        "strength": "可靠、謹慎、深思熟慮、擅長將計畫變成流程。",
        "blindspot": "經常拖延、因細節分心、需要很多資料才願意行動；常太慢建立動能，容易收集雜物，遇到混亂就想逃避。",
        "success": "如果能按照自己的步驟進行，就像龜兔賽跑贏得比賽的烏龜，避開舞台，樂於讓別人展現，幕後控制好步調就好。",
        "failure": "從未建立可起步的資產，或是找了門檻較低的方式進入市場，而沒有發揮強項找尋會增值的資產。",
        "famous": "華倫·巴菲特 (成熟期)。",
        "opposite": "明星",
        "triangle": "積蓄者、技師、支持者"
    },
    "地主 (Lord)": {
        "freq": "鋼鐵", "color": "#60a5fa",
        "thinking": "直覺/感官", "action": "內傾",
        "best_role": "最佳現金流管理者",
        "dev_area": "資料分析、成本控制、系統管理、資產監控",
        "wealth_flow": "掌控現金流資產",
        "team_role": "調度、資料管理、透過計算、資料、報表進行溝通。",
        "desc": "你擅長處理細節，但常過度小心。擅長回答關於『怎麼作(How)』的問題。",
        "strength": "善於控制、重視細節、善於分析，能找出別人遺漏的差異、能列舉每個細節。",
        "blindspot": "重視任務更甚於關係、對社會繁文縟節沒耐心，經常陷入過度組織化，常未見大局或錯過重要事件。",
        "success": "專注後端細節、不處理前端事務、掌控流程就能改善盈虧。",
        "failure": "處於創作或激勵他人的環境時，專斷的風格容易讓人難受，或沒有可以取得有效營運所需的資料，容易覺得受挫。",
        "famous": "拉克希米·米塔爾、約翰·洛克斐勒、雷·克洛克、亨利·福特。",
        "opposite": "火焰型天才",
        "triangle": "地主、創作者、媒合者"
    },
    "技師 (Mechanic)": {
        "freq": "鋼鐵/發電機", "color": "#03A9F4",
        "thinking": "直覺", "action": "內傾",
        "best_role": "最佳系統開發者",
        "dev_area": "系統優化、流程簡化、架構設計、自動化工程",
        "wealth_flow": "創造更好的系統",
        "team_role": "有創意方式的解決問題、改善提昇事物、規劃團隊的各個角色、以流程圖或心智圖來溝通。",
        "desc": "最擅長精煉既有的產品 or 流程。讓事物變得更精簡、更自動、更好用。",
        "strength": "創新、完美主義、易找出沒效率的地方、善簡化、複製。",
        "blindspot": "離群索居、過於有條理缺乏彈性、重視完美而不太願意改變。",
        "success": "處理業務流程中找出改良方法；可自由拆解事物，就能有非常好的表現。",
        "failure": "不擅制定計畫和策略，沒有相關成熟要素，與正確產品和團隊的運作環境，容易因眼前不完美而分心。",
        "famous": "馬克·祖克柏、華特·迪士尼、亨利·福特 (後期)。",
        "opposite": "媒合者",
        "triangle": "技師、明星、商人"
    }
}

# 4. 初始化 Session State (使用 responses 記錄每題答案)
if 'responses' not in st.session_state:
    st.session_state.responses = {}
if 'step' not in st.session_state:
    st.session_state.step = 0
if 'uname' not in st.session_state:
    st.session_state.uname = ""
if 'uemail' not in st.session_state:
    st.session_state.uemail = ""
if 'start_time' not in st.session_state:
    st.session_state.start_time = None
if 'duration_sec' not in st.session_state:
    st.session_state.duration_sec = None

# 網址 ?rid= 自動還原（防止按 F5 重整遺失結果）
if st.session_state.uname == "" and "rid" in st.query_params:
    _restored = load_result_by_rid(st.query_params["rid"])
    if _restored:
        st.session_state.uname = _restored["uname"]
        st.session_state.uemail = _restored["uemail"]
        st.session_state.responses = _restored["responses"]
        st.session_state.duration_sec = _restored["duration_sec"]
        st.session_state.step = len(questions)
        st.session_state.logged = True
        st.session_state.balloons_shown = True

# 5. 邏輯處理
def calculate_scores():
    scores = {"D": 0, "B": 0, "T": 0, "S": 0}
    for q_idx, energy in st.session_state.responses.items():
        if energy in scores:
            scores[energy] += 1
    return scores


def _fmt_duration(sec):
    mins, secs = divmod(int(round(sec)), 60)
    return f"{mins} 分 {secs} 秒" if mins > 0 else f"{secs} 秒"


def render_admin_dashboard():
    """開發者後台：瀏覽所有受測者逐題作答、下載完整 4 頁 PDF、題庫健檢"""
    st.markdown(
        """
        <style>
        .block-container {
            max-width: 1180px !important;
            padding-top: 2rem !important;
            padding-bottom: 3rem !important;
        }
        [data-testid="stMetric"] {
            background: linear-gradient(135deg, #1e293b 0%, #0f172a 100%);
            border: 1px solid #334155;
            border-radius: 12px;
            padding: 14px 18px;
        }
        [data-testid="stMetricLabel"] {
            color: #94a3b8 !important;
            font-size: 0.9rem !important;
        }
        [data-testid="stMetricValue"] {
            color: #f8fafc !important;
            font-size: 1.65rem !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    hdr_col1, hdr_col2 = st.columns([4, 1])
    with hdr_col1:
        st.title("🛠️ 開發者後台")
        st.caption("測驗數據總覽・受測者逐題作答・完整 4 頁 PDF 報告・題庫健檢分析")
    with hdr_col2:
        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("返回測驗首頁", use_container_width=True):
            st.query_params.clear()
            st.rerun()

    # Google 試算表雲端同步狀態列
    gs_cfg = _get_gsheet_config()
    if gs_cfg is None:
        st.info("🟡 **儲存模式：本機 CSV**（尚未在 `secrets.toml` 設定 Google 試算表；部署至 Streamlit Cloud 前填妥即可自動啟用雲端永久保存）")
    else:
        ws_obj, gs_err = _open_gsheet_worksheet()
        if ws_obj is None or gs_err:
            st.error(f"🔴 **Google 試算表連線異常**：{gs_err}")
        else:
            cloud_recs = _fetch_gsheet_records_cached(gs_cfg[0], gs_cfg[1])
            cloud_keys = {_record_dedup_key(r) for r in cloud_recs}
            unsynced_cnt = sum(1 for r in _load_local_csv_records() if _record_dedup_key(r) not in cloud_keys)

            gs_c1, gs_c2, gs_c3 = st.columns([3.2, 1, 1.3])
            with gs_c1:
                st.success(f"🟢 **雲端永久同步已啟用**：已連線 Google 試算表「{gs_cfg[1]}」（雲端目前 {len(cloud_recs)} 筆）")
            with gs_c2:
                if st.button("🔄 重新抓取雲端", use_container_width=True):
                    _fetch_gsheet_records_cached.clear()
                    st.rerun()
            with gs_c3:
                if unsynced_cnt > 0:
                    if st.button(f"☁️ 補傳本機 {unsynced_cnt} 筆上雲端", use_container_width=True):
                        added, s_err = sync_local_records_to_gsheet()
                        if s_err:
                            st.error(f"補傳失敗：{s_err}")
                        else:
                            st.toast(f"已將 {added} 筆本機紀錄同步至 Google 試算表！")
                            st.rerun()

    records = load_all_records()
    if not records:
        st.info("目前尚無測驗紀錄。")
        return

    # 頂部 KPI
    total_cnt = len(records)
    high_cnt = sum(1 for r in records if (r.get("Consistency") or "").startswith("高"))
    valid_durs = []
    profile_counts = {}
    for r in records:
        raw_d = (r.get("DurationSec") or "").strip()
        if raw_d:
            try:
                dv = float(raw_d)
                if dv > 0:
                    valid_durs.append(dv)
            except ValueError:
                pass
        pf = (r.get("FinalProfile") or "未知").strip() or "未知"
        profile_counts[pf] = profile_counts.get(pf, 0) + 1

    avg_dur_txt = _fmt_duration(sum(valid_durs) / len(valid_durs)) if valid_durs else "尚無計時"
    top_profile = max(profile_counts.items(), key=lambda x: x[1])[0].split(" ")[0]

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("總測驗人數", f"{total_cnt} 人")
    k2.metric("高可信度比例", f"{round(high_cnt / total_cnt * 100)}%", f"{high_cnt}/{total_cnt} 筆")
    k3.metric("平均作答時間", avg_dur_txt, f"{len(valid_durs)} 筆有效計時")
    k4.metric("最常見天賦", top_profile, f"{profile_counts[max(profile_counts, key=lambda k: profile_counts[k])]} 人")

    st.markdown("---")
    tab_records, tab_audit = st.tabs(["📋 受測者明細與報告", "📊 題庫健檢與耗時統計"])

    energy_names = {"D": "D 發電機", "B": "B 火焰", "T": "T 節奏", "S": "S 鋼鐵"}
    opp_map = {"D": "T", "T": "D", "B": "S", "S": "B"}

    with tab_records:
        rev_records = list(reversed(records))

        def _fmt_consistency_badge(raw_c: str) -> str:
            c = (raw_c or "").strip()
            if c.startswith("高"):
                return "🟢 高"
            if c.startswith("中"):
                return f"🟡 {c}"
            if c:
                return f"🔴 {c}"
            return "—"

        def _fmt_row_dur(raw_d: str) -> str:
            try:
                v = float((raw_d or "").strip())
                return _fmt_duration(v) if v > 0 else "—"
            except ValueError:
                return "—"

        # 搜尋與篩選列
        f_col1, f_col2, f_col3 = st.columns([2.2, 1.4, 1.2])
        with f_col1:
            kw = st.text_input("🔍 搜尋姓名、Email 或天賦角色", placeholder="輸入關鍵字篩選...", key="adm_search").strip().lower()
        with f_col2:
            c_filter = st.selectbox(
                "一致性篩選",
                ["全部", "🟢 僅高可信", "🟡 僅輕微矛盾", "🔴 僅低可信/異常"],
                key="adm_c_filter",
            )
        with f_col3:
            st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
            st.download_button(
                label="📥 匯出 CSV",
                data=records_to_csv_bytes(records),
                file_name=f"results_log_{datetime.now().strftime('%Y%m%d')}.csv",
                mime="text/csv",
                use_container_width=True,
            )

        filtered_records = []
        for r in rev_records:
            c_txt = (r.get("Consistency") or "").strip()
            if c_filter == "🟢 僅高可信" and not c_txt.startswith("高"):
                continue
            if c_filter == "🟡 僅輕微矛盾" and not c_txt.startswith("中"):
                continue
            if c_filter == "🔴 僅低可信/異常" and (c_txt.startswith("高") or c_txt.startswith("中")):
                continue
            if kw:
                hay = f"{r.get('Name', '')} {r.get('Email', '')} {r.get('FinalProfile', '')} {r.get('RecordID', '')}".lower()
                if kw not in hay:
                    continue
            filtered_records.append(r)

        st.caption(f"顯示 {len(filtered_records)} / {len(rev_records)} 筆紀錄（最新排最前）")

        summary_rows = [
            {
                "時間": r.get("Timestamp", ""),
                "姓名": r.get("Name", "") or "受測者",
                "Email": r.get("Email", "") or "—",
                "天賦角色": r.get("FinalProfile", ""),
                "發電機": f"{r.get('Dynamo%', '')}%" if r.get("Dynamo%") else "—",
                "火焰": f"{r.get('Blaze%', '')}%" if r.get("Blaze%") else "—",
                "節奏": f"{r.get('Tempo%', '')}%" if r.get("Tempo%") else "—",
                "鋼鐵": f"{r.get('Steel%', '')}%" if r.get("Steel%") else "—",
                "作答耗時": _fmt_row_dur(r.get("DurationSec", "")),
                "一致性": _fmt_consistency_badge(r.get("Consistency", "")),
                "ID": r.get("RecordID", "") or "—",
            }
            for r in filtered_records
        ]
        st.dataframe(summary_rows, use_container_width=True, hide_index=True)

        with st.expander("🗑️ 批次刪除測試紀錄（可多選或一鍵選取測試資料）"):
            batch_labels = [
                f"{i + 1}. {r.get('Timestamp', '')}｜{r.get('Name', '') or '受測者'} — {r.get('FinalProfile', '')} ({r.get('RecordID', '') or '無ID'})"
                for i, r in enumerate(rev_records)
            ]
            qb1, qb2, _ = st.columns([1.4, 1.5, 2.5])
            with qb1:
                if st.button("⚡ 預選疑似測試／低可信", use_container_width=True, key="batch_pick_test"):
                    sus_idx = [
                        i
                        for i, r in enumerate(rev_records)
                        if (r.get("Name") or "").strip().lower() in {"test", "qq", "aa", "123", "asdf", "測試"}
                        or (r.get("Consistency") or "").strip().startswith("低")
                    ]
                    st.session_state["batch_del_select"] = sus_idx
                    st.session_state.pop("batch_del_armed", None)
                    st.rerun()
            with qb2:
                if filtered_records and len(filtered_records) < len(rev_records):
                    if st.button(f"☑️ 預選目前篩選 ({len(filtered_records)} 筆)", use_container_width=True, key="batch_pick_filtered"):
                        f_keys = {_record_dedup_key(r) for r in filtered_records}
                        st.session_state["batch_del_select"] = [
                            i for i, r in enumerate(rev_records) if _record_dedup_key(r) in f_keys
                        ]
                        st.session_state.pop("batch_del_armed", None)
                        st.rerun()

            selected_indices = st.multiselect(
                "勾選要刪除的紀錄（可一次選多筆）：",
                options=list(range(len(rev_records))),
                format_func=lambda i: batch_labels[i],
                key="batch_del_select",
            )
            if selected_indices:
                if not st.session_state.get("batch_del_armed", False):
                    if st.button(f"🗑️ 刪除所選 {len(selected_indices)} 筆紀錄", key="batch_del_arm"):
                        st.session_state["batch_del_armed"] = True
                        st.rerun()
                else:
                    st.warning(f"⚠️ 確定要永久刪除這 **{len(selected_indices)} 筆**紀錄嗎？此動作會同步從 Google 試算表與本機移除，無法復原。")
                    bc1, bc2, _ = st.columns([1.4, 1, 3])
                    with bc1:
                        if st.button(f"✅ 確認永久刪除 ({len(selected_indices)} 筆)", type="primary", use_container_width=True, key="batch_del_ok"):
                            targets = [rev_records[i] for i in selected_indices]
                            cnt, b_err = delete_records(targets)
                            st.session_state.pop("batch_del_armed", None)
                            st.session_state.pop("batch_del_select", None)
                            if b_err:
                                st.error(f"部分或全部刪除失敗：{b_err}")
                            else:
                                st.toast(f"已批次刪除 {cnt or len(targets)} 筆紀錄！")
                                st.rerun()
                    with bc2:
                        if st.button("取消", use_container_width=True, key="batch_del_cancel"):
                            st.session_state.pop("batch_del_armed", None)
                            st.rerun()

        st.markdown("---")
        st.subheader("🔎 查看單一受測者完整報告與逐題作答")

        target_pool = filtered_records if filtered_records else rev_records
        options = [
            f"{i + 1}. {r.get('Timestamp', '')}｜{r.get('Name', '') or '受測者'} — {r.get('FinalProfile', '')}"
            for i, r in enumerate(target_pool)
        ]
        sel_idx = st.selectbox("選擇受測者（最新排最前）：", range(len(options)), format_func=lambda i: options[i])
        rec = target_pool[sel_idx]

        r_name = rec.get("Name", "") or "受測者"
        r_email = rec.get("Email", "") or "未填寫"
        r_profile = rec.get("FinalProfile", "")
        r_rid = rec.get("RecordID", "")
        r_responses = {i: (rec.get(f"Q{i}") or "").strip() for i in range(1, 26)}
        r_scores = {k: sum(1 for v in r_responses.values() if v == k) for k in ("D", "B", "T", "S")}
        r_total = sum(r_scores.values()) or 1
        d_p = round(r_scores["D"] / r_total * 100)
        b_p = round(r_scores["B"] / r_total * 100)
        t_p = round(r_scores["T"] / r_total * 100)
        s_p = round(r_scores["S"] / r_total * 100)

        try:
            r_dur_sec = float((rec.get("DurationSec") or "").strip())
        except ValueError:
            r_dur_sec = 0.0
        r_dur_txt = _fmt_duration(r_dur_sec) if r_dur_sec > 0 else "未記錄"
        r_speed_emoji, r_speed_label, _ = get_speed_style(r_dur_sec) if r_dur_sec > 0 else ("", "", "")

        _, c_badge, c_flags = evaluate_consistency(r_responses, r_scores)
        flag_str = "；".join(c_flags) if c_flags else "無異常"
        p_color = profile_details.get(r_profile, {}).get("color", "#3b82f6")
        speed_html = f" · {r_speed_emoji} {r_speed_label}" if r_speed_label else ""
        rid_html = f'<a href="/?rid={html.escape(r_rid)}" target="_blank" style="color:#60a5fa; text-decoration:none;">🔗 開啟前台結果頁 (rid={html.escape(r_rid)})</a>' if r_rid else ""

        st.markdown(
            f"""
            <div style="background:linear-gradient(135deg, #1e293b 0%, #0f172a 100%); border:1px solid #334155; border-left:5px solid {p_color}; border-radius:12px; padding:16px 20px; margin:10px 0 16px 0;">
                <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:10px;">
                    <div>
                        <span style="font-size:1.35rem; font-weight:800; color:#f8fafc;">{html.escape(r_name)}</span>
                        <span style="color:#94a3b8; font-size:0.9rem; margin-left:10px;">{html.escape(r_email)}</span>
                    </div>
                    <span style="background:{p_color}22; color:{p_color}; border:1px solid {p_color}66; padding:4px 12px; border-radius:999px; font-weight:700; font-size:0.95rem;">{html.escape(r_profile)}</span>
                </div>
                <div style="display:flex; gap:14px; flex-wrap:wrap; margin-bottom:10px; font-size:0.95rem;">
                    <span><strong style="color:#fbbf24;">發電機</strong> {d_p}% ({r_scores['D']}題)</span>
                    <span><strong style="color:#f87171;">火焰</strong> {b_p}% ({r_scores['B']}題)</span>
                    <span><strong style="color:#a78bfa;">節奏</strong> {t_p}% ({r_scores['T']}題)</span>
                    <span><strong style="color:#60a5fa;">鋼鐵</strong> {s_p}% ({r_scores['S']}題)</span>
                </div>
                <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; color:#cbd5e1; font-size:0.88rem; border-top:1px solid #334155; padding-top:8px;">
                    <span>⏱️ {r_dur_txt}{speed_html}　｜　{c_badge}（{html.escape(flag_str)}）</span>
                    {rid_html}
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        # 產生該受測者的 4 頁完整 PDF（含致富法則）與 PNG 圖卡
        if r_profile in profile_details:
            p_data = profile_details[r_profile]
            p_short = r_profile.split(" ")[0]
            wi = WEALTH_RULES.get(r_profile, {})
            strategies = wi.get("strategies", [])
            safe_fn = sanitize_filename(r_name)

            radar_b = generate_radar_only_image(d_p, b_p, t_p, s_p)
            pdf_b = create_pdf(
                r_name,
                r_profile,
                p_data,
                r_scores,
                r_dur_txt if r_dur_sec > 0 else "",
                r_speed_label,
                img_bytes=radar_b,
                strategies=strategies,
                wealth_info=wi,
            )
            png_b = generate_result_image(
                r_name,
                p_short,
                d_p, b_p, t_p, s_p,
                r_dur_txt if r_dur_sec > 0 else "",
                r_speed_label,
            )

            dc1, dc2 = st.columns(2)
            with dc1:
                if pdf_b is not None:
                    st.download_button(
                        label="📄 下載完整 4 頁 PDF 報告（含致富法則）",
                        data=pdf_b,
                        file_name=f"天賦能量圖譜報告_{safe_fn}.pdf",
                        mime="application/pdf",
                        type="primary",
                        use_container_width=True,
                        key=f"adm_pdf_{sel_idx}",
                    )
                else:
                    st.warning("目前環境缺少中文字型，無法生成 PDF。")
            with dc2:
                st.download_button(
                    label="📸 下載天賦圖卡 (PNG)",
                    data=png_b,
                    file_name=f"天賦能量圖譜_{safe_fn}.png",
                    mime="image/png",
                    use_container_width=True,
                    key=f"adm_png_{sel_idx}",
                )

        # 刪除測試紀錄（二次確認，同步刪除 Google 試算表與本機 CSV）
        del_state_key = f"confirm_del_{_record_dedup_key(rec)}"
        if not st.session_state.get(del_state_key, False):
            if st.button("🗑️ 刪除此筆測試紀錄", key=f"del_arm_{sel_idx}"):
                st.session_state[del_state_key] = True
                st.rerun()
        else:
            st.warning(f"⚠️ 確定要永久刪除「**{r_name}**（{rec.get('Timestamp', '')}）」嗎？此動作會同步從 Google 試算表與本機移除，無法復原。")
            del_c1, del_c2, _ = st.columns([1.2, 1, 3])
            with del_c1:
                if st.button("✅ 確認永久刪除", type="primary", use_container_width=True, key=f"del_ok_{sel_idx}"):
                    ok, del_err = delete_record(rec)
                    st.session_state.pop(del_state_key, None)
                    if ok:
                        st.toast(f"已刪除「{r_name}」的紀錄")
                        st.rerun()
                    else:
                        st.error(f"刪除失敗：{del_err}")
            with del_c2:
                if st.button("取消", use_container_width=True, key=f"del_cancel_{sel_idx}"):
                    st.session_state.pop(del_state_key, None)
                    st.rerun()

        st.markdown("#### 25 題逐題作答明細")
        only_check_qs = st.checkbox("只看反向題與對立檢查題（Q1、Q18、Q21、Q22、Q23）", value=False, key=f"chk_only_{sel_idx}")
        detail_rows = []
        for q in questions:
            qid = q["id"]
            if only_check_qs and qid not in (1, 18, 21, 22, 23):
                continue
            ans = r_responses.get(qid, "")
            note = ""
            if qid == 18 and ans in opp_map:
                note = f"反向題（實際最弱：{energy_names[opp_map[ans]]}）"
            elif qid == 22 and ans in opp_map:
                note = f"反向題（實際絕不會：{energy_names[opp_map[ans]]}）"
            elif qid == 23:
                note = "與 Q18 對立檢查"
            elif qid in (1, 21):
                note = "與 Q22 對立檢查"

            detail_rows.append(
                {
                    "題號": f"Q{qid}",
                    "題目": q["q"],
                    "受測者選擇": get_option_label(q, ans),
                    "計分屬性": energy_names.get(ans, ans or "—"),
                    "備註": note,
                }
            )
        st.dataframe(detail_rows, use_container_width=True, hide_index=True)

    with tab_audit:
        st.subheader("⏱️ 各天賦人數與平均耗時")
        pf_counts: dict[str, int] = {}
        pf_durs: dict[str, list[float]] = {}
        for r in records:
            pf = (r.get("FinalProfile") or "未知").strip() or "未知"
            pf_counts[pf] = pf_counts.get(pf, 0) + 1
            pf_durs.setdefault(pf, [])
            raw_d = (r.get("DurationSec") or "").strip()
            if raw_d:
                try:
                    dv = float(raw_d)
                    if dv > 0:
                        pf_durs[pf].append(dv)
                except ValueError:
                    pass

        pf_rows = [
            {
                "天賦角色": pf,
                "人數": cnt,
                "佔比": f"{round(cnt / total_cnt * 100)}%",
                "有效計時筆數": len(pf_durs[pf]),
                "平均耗時": _fmt_duration(sum(pf_durs[pf]) / len(pf_durs[pf])) if pf_durs[pf] else "—",
            }
            for pf, cnt in sorted(pf_counts.items(), key=lambda x: -x[1])
        ]
        st.dataframe(pf_rows, use_container_width=True, hide_index=True)

        st.markdown("---")
        st.subheader("🔍 25 題選項分佈與偏斜檢查")
        st.caption("樣本 ≥ 3 筆時，單一選項佔比 ≥ 60% 會標記「偏斜」；樣本 ≥ 5 筆時，出現 0 次選項會標記「冷門選項」。")

        audit_rows = []
        flagged_qs = []
        for q in questions:
            qid = q["id"]
            counts = {"D": 0, "B": 0, "T": 0, "S": 0}
            for r in records:
                val = (r.get(f"Q{qid}") or "").strip()
                if val in counts:
                    counts[val] += 1
            valid = sum(counts.values())
            max_cnt = max(counts.values())
            min_cnt = min(counts.values())
            max_pct = round(max_cnt / valid * 100) if valid > 0 else 0

            flags = []
            if valid >= 3 and max_cnt / valid >= 0.6:
                flags.append("⚠️ 偏斜 (≥60%)")
            if valid >= 5 and min_cnt == 0:
                flags.append("⚠️ 含 0 次選項")
            status = " / ".join(flags) if flags else "✅ 正常"
            if flags:
                flagged_qs.append((q, counts, valid, status))

            audit_rows.append(
                {
                    "題號": f"Q{qid}",
                    "題目": q["q"],
                    "D 發電機": counts["D"],
                    "B 火焰": counts["B"],
                    "T 節奏": counts["T"],
                    "S 鋼鐵": counts["S"],
                    "有效數": valid,
                    "最高佔比": f"{max_pct}%",
                    "狀態": status,
                }
            )
        st.dataframe(audit_rows, use_container_width=True, hide_index=True)

        if flagged_qs:
            with st.expander(f"🔎 展開檢視被標記的題目（共 {len(flagged_qs)} 題）"):
                for q, counts, valid, status in flagged_qs:
                    st.markdown(f"**Q{q['id']}. {q['q']}** — {status}（有效 {valid} 筆）")
                    for label, val in q["opts"].items():
                        pct = round(counts[val] / valid * 100) if valid > 0 else 0
                        st.write(f"- `{val}` {label}：**{counts[val]} 次**（{pct}%）")
                    st.markdown("")


# 6. 介面渲染（若網址帶正確 ?admin=<admin_key> 則進入開發者後台）
if st.query_params.get("admin") == get_admin_key():
    render_admin_dashboard()
    st.stop()

if st.session_state.uname == "":
    st.title("🏹 天賦能量圖譜")
    st.info("了解你的自然能量，找到阻力最小的路徑。共 25 題情境單選，約 2 分鐘完成。")
    with st.form("start_form"):
        name_input = st.text_input("請先輸入受測者姓名：", placeholder="輸入姓名後按 Enter 即可開始")
        email_input = st.text_input("聯絡 Email（選填）：", placeholder="example@gmail.com")
        submitted = st.form_submit_button("開始評測 🚀", type="primary", use_container_width=True)
        if submitted:
            clean_name = name_input.strip()
            clean_email = email_input.strip()
            if not clean_name:
                st.warning("請輸入姓名再開始！")
            elif clean_email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", clean_email):
                st.warning("Email 格式看起來不正確，請確認後再試。")
            else:
                st.session_state.uname = clean_name
                st.session_state.uemail = clean_email
                st.session_state.start_time = time.monotonic()
                st.session_state.duration_sec = None
                st.rerun()

elif st.session_state.step < len(questions):
    # --- 視覺優化：階段提示 ---
    q_step = st.session_state.step + 1
    total_q = len(questions)
    
    if q_step <= 5:
        st.markdown("### 🧩 Part 1: 關於你的特質")
    elif q_step <= 9:
        st.markdown("### ⚡ Part 2: 你的優勢與地雷")
    elif q_step <= 15:
        st.markdown("### 💼 Part 3: 工作與專案偏好")
    else:
        st.markdown("### 🏔️ Part 4: 生活與價值觀")
        
    # 進度條優化
    st.progress(q_step / total_q, text=f"進度：{q_step}/{total_q}（點選選項自動下一題）")

    q_data = questions[st.session_state.step]
    
    # --- 視覺優化：題目卡片（統一 Slate/Blue 風格）---
    st.markdown(f"""
    <div class="q-container">
        <h3 style="margin:0; color:#f8fafc;">Q{q_data['id']}. {q_data['q']}</h3>
    </div>
    """, unsafe_allow_html=True)
    
    # 點選即跳題選項按鈕
    q_id = q_data["id"]
    saved_val = st.session_state.responses.get(q_id)
    for idx, (label, val) in enumerate(q_data["opts"].items()):
        btn_type = "primary" if saved_val == val else "secondary"
        if st.button(label, key=f"opt_{q_id}_{idx}", use_container_width=True, type=btn_type):
            st.session_state.responses[q_id] = val
            st.session_state.step += 1
            st.rerun()

    if st.session_state.step > 0:
        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("⬅️ 上一題"):
            st.session_state.step -= 1
            st.rerun()

# 7. 結果頁面
else:
    if "balloons_shown" not in st.session_state:
        st.balloons()
        st.session_state.balloons_shown = True
    scores = calculate_scores()
    if st.session_state.duration_sec is None:
        st.session_state.duration_sec = (
            round(time.monotonic() - st.session_state.start_time, 1)
            if st.session_state.start_time is not None
            else 0.0
        )
    duration_sec = st.session_state.duration_sec
    _mins, _secs = divmod(int(round(duration_sec)), 60)
    duration_text = f"{_mins} 分 {_secs} 秒" if _mins > 0 else f"{_secs} 秒"
    speed_emoji, speed_label, speed_desc = get_speed_style(duration_sec)
    
    # 計算百分比
    total = sum(scores.values()) if sum(scores.values()) > 0 else 1
    d_pct = round((scores["D"] / total) * 100)
    b_pct = round((scores["B"] / total) * 100)
    t_pct = round((scores["T"] / total) * 100)
    s_pct = round((scores["S"] / total) * 100)
    
    # 先判定角色 (提前到 header 前，這樣上方能顯示)
    OPPOSITE = {"D": "T", "T": "D", "B": "S", "S": "B"}
    PRIORITY = {"D": 0, "B": 1, "T": 2, "S": 3}

    sorted_freqs = sorted(scores.items(), key=lambda x: (-x[1], PRIORITY[x[0]]))
    top1, score1 = sorted_freqs[0]
    top2, score2 = sorted_freqs[1]
    is_opposite_tie = (top2 == OPPOSITE[top1] and score2 == score1)
    # 第二名是對立能量 → 不構成混合型，改取第三名（相鄰能量）當候選
    if top2 == OPPOSITE[top1]:
        top2, score2 = sorted_freqs[2]

    c_level, c_badge, c_flags = evaluate_consistency(st.session_state.responses, scores)
    c_note = f"{c_level}: {'; '.join(c_flags)}" if c_flags else "高"

    is_hybrid = (not is_opposite_tie) and score1 > 0 and (score2 / score1) >= 0.6

    pure_map = {
        "D": "創作者 (Creator)",
        "B": "支持者 (Supporter)",
        "T": "商人 (Trader)",
        "S": "地主 (Lord)",
    }
    hybrid_map = {
        frozenset(["D", "B"]): "明星 (Star)",
        frozenset(["B", "T"]): "媒合者 (Deal Maker)",
        frozenset(["T", "S"]): "積蓄者 (Accumulator)",
        frozenset(["S", "D"]): "技師 (Mechanic)",
    }
    pair = frozenset([top1, top2])
    final_profile = hybrid_map[pair] if (is_hybrid and pair in hybrid_map) else pure_map[top1]
    
    p_data = profile_details[final_profile]
    profile_short = final_profile.split(' ')[0]  # e.g. "技師"
    theme_color = p_data["color"]
    safe_html_name = html.escape(st.session_state.uname)
    safe_file_name = sanitize_filename(st.session_state.uname)

    # 首屏核心結論 + 四大能量
    st.markdown(f"""
    <div style="background:linear-gradient(135deg, #1e293b 0%, #0f172a 100%); border-left:5px solid {theme_color}; padding:20px 24px; border-radius:12px; margin-bottom:20px;">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:6px;">
            <span style="color:#94a3b8; font-size:0.95em;">Hi {safe_html_name}，你的測驗結果是</span>
            <span style="background:#334155; color:#e2e8f0; padding:4px 12px; border-radius:999px; font-size:0.85em; border:1px solid #475569;">⏱️ {duration_text} · {speed_emoji} {speed_label}</span>
        </div>
        <div style="font-size:2em; font-weight:900; color:{theme_color}; margin-bottom:6px;">{final_profile}</div>
        <div style="color:#e2e8f0; font-size:1.05em;">{p_data['desc']}</div>
    </div>
    <div class="result-header">我的天賦能量圖譜</div>
    <div class="result-stats">
        <div class="stat-item"><span style="color:#fbbf24">發電機：</span> {d_pct}%</div>
        <div class="stat-item"><span style="color:#f87171">火焰：</span> {b_pct}%</div>
        <div class="stat-item"><span style="color:#a78bfa">節奏：</span> {t_pct}%</div>
        <div class="stat-item"><span style="color:#60a5fa">鋼鐵：</span> {s_pct}%</div>
    </div>
    <br>
    """, unsafe_allow_html=True)
    
    # 雷達圖數據準備 (八角色 + 四能量)
    labels = ["創作者", "明星", "支持者", "媒合者", "商人", "積蓄者", "地主", "技師"]
    r_vals = [
        d_pct,              # 創作者 (Dynamo)
        (d_pct + b_pct)/2,  # 明星 (Dynamo/Blaze)
        b_pct,              # 支持者 (Blaze)
        (b_pct + t_pct)/2,  # 媒合者 (Blaze/Tempo)
        t_pct,              # 商人 (Tempo)
        (t_pct + s_pct)/2,  # 積蓄者 (Tempo/Steel)
        s_pct,              # 地主 (Steel)
        (s_pct + d_pct)/2   # 技師 (Steel/Dynamo)
    ]
    r_vals.append(r_vals[0])
    labels.append(labels[0])
    
    fig = go.Figure()
    max_val = max(r_vals) * 1.2 if max(r_vals) > 0 else 10

    # 1. 繪製放射狀虛線 (Axes)
    for i in range(8):
        fig.add_trace(go.Scatterpolar(
            r=[0, max_val],
            theta=[labels[i], labels[i]],
            mode='lines',
            line=dict(color='#94a3b8', width=1, dash='dash'),
            showlegend=False,
            hoverinfo='skip'
        ))

    # 2. 繪製八角形網格
    for level in [0.2, 0.4, 0.6, 0.8, 1.0]:
        r_grid = [max_val * level] * 9
        fig.add_trace(go.Scatterpolar(
            r=r_grid,
            theta=labels,
            mode='lines',
            line=dict(color='#94a3b8', width=1),
            showlegend=False,
            hoverinfo='skip'
        ))

    # 3. 繪製主要數據
    fig.add_trace(go.Scatterpolar(
        r=r_vals,
        theta=labels,
        fill='toself',
        fillcolor='rgba(59, 130, 246, 0.15)',
        line=dict(color='#2563eb', width=3),
        marker=dict(size=8, color='#fbbf24')
    ))

    # 4. 八角色外圍黃色圓點 (裝飾)
    dot_r = [max_val * 1.02] * 8
    fig.add_trace(go.Scatterpolar(
        r=dot_r,
        theta=labels[:-1],
        mode='markers',
        marker=dict(size=10, color='#fbbf24'),
        showlegend=False,
        hoverinfo='skip'
    ))

    fig.update_layout(
        polar=dict(
            radialaxis=dict(visible=False, range=[0, max_val * 1.1]),
            angularaxis=dict(
                visible=True,
                showline=False,
                showgrid=False,
                tickfont=dict(size=13, color='#e2e8f0'),
                direction="clockwise",
                rotation=90,
            ),
            bgcolor='rgba(255,255,255,0)'
        ),
        annotations=[
            # 四大能量標籤 (創作者在上，順時針)
            dict(x=0.5, y=0.73, text="<b>發電機</b>", showarrow=False, font=dict(size=14, color="#fbbf24")),
            dict(x=0.73, y=0.5, text="<b>火焰</b>", showarrow=False, font=dict(size=14, color="#f87171")),
            dict(x=0.5, y=0.27, text="<b>節奏</b>", showarrow=False, font=dict(size=14, color="#a78bfa")),
            dict(x=0.27, y=0.5, text="<b>鋼鐵</b>", showarrow=False, font=dict(size=14, color="#60a5fa")),
            # 內傾/外傾標籤
            dict(x=0.35, y=0.32, text="內傾", showarrow=False, font=dict(size=12, color="#94a3b8")),
            dict(x=0.65, y=0.32, text="外傾", showarrow=False, font=dict(size=12, color="#94a3b8")),
        ],
        showlegend=False,
        margin=dict(l=60, r=60, t=40, b=40),
        height=450,
        paper_bgcolor="rgba(0,0,0,0)"
    )
    st.plotly_chart(fig, use_container_width=True, config={'staticPlot': True})

    img_bytes = generate_result_image(st.session_state.uname, profile_short, d_pct, b_pct, t_pct, s_pct, duration_text, speed_label)


    # --- 7.5 自動紀錄數據 (僅記錄一次) ---
    if "logged" not in st.session_state:
        _rid = log_results_to_csv(st.session_state.uname, st.session_state.uemail, st.session_state.responses, scores, final_profile, c_note, duration_sec)
        st.session_state.logged = True
        st.query_params["rid"] = _rid

    # --- 8. 視覺優化：專業天賦報告卡 (動態主題色) ---
    st.markdown("---")
    
    if "發電機" in p_data["freq"] and "火焰" not in p_data["freq"] and "鋼鐵" not in p_data["freq"]: icon = "💡"
    elif "發電機" in p_data["freq"] and "火焰" in p_data["freq"]: icon = "🌟"
    elif "火焰" in p_data["freq"] and "節奏" not in p_data["freq"]: icon = "🤝"
    elif "火焰" in p_data["freq"] and "節奏" in p_data["freq"]: icon = "🔗"
    elif "節奏" in p_data["freq"] and "鋼鐵" not in p_data["freq"]: icon = "📉"
    elif "節奏" in p_data["freq"] and "鋼鐵" in p_data["freq"]: icon = "📦"
    elif "鋼鐵" in p_data["freq"] and "發電機" not in p_data["freq"]: icon = "🏰"
    else: icon = "⚙️"

    card_html = f"""
<div class="report-card">
<div class="card-left">
<div class="profile-icon-box" style="border-color:{theme_color};">{icon}</div>
<div class="profile-name-main" style="color:{theme_color};">{profile_short}</div>
<div class="info-box-yellow" style="border-color:{theme_color};">
<div><span style="color:{theme_color};">能量頻率：</span>{p_data['freq']}</div>
<div><span style="color:{theme_color};">思維傾向：</span>{p_data['thinking']}</div>
<div><span style="color:{theme_color};">行為傾向：</span>{p_data['action']}</div>
</div>
<div class="best-role-title">{p_data['best_role']}</div>
<div class="dev-area-box" style="border-color:{theme_color};">
<div class="dev-area-label" style="color:{theme_color};">適合發展：</div>
<div class="dev-area-content">{p_data['dev_area']}</div>
</div>
</div>
<div class="card-right" style="border-color:{theme_color};">
<div class="content-section">
<span class="content-label">團隊角色：</span>
<span class="content-value">{p_data['team_role']}</span>
</div>
<div class="content-section">
<span class="content-label">優點：</span>
<span class="content-value">{p_data['strength']}</span>
</div>
<div class="content-section">
<span class="content-label">缺點：</span>
<span class="content-value">{p_data['blindspot']}</span>
</div>
<div class="content-section">
<span class="content-label">成功之道：</span>
<span class="content-value">{p_data['success']}</span>
</div>
<div class="content-section">
<span class="content-label">失敗導因：</span>
<span class="content-value">{p_data['failure']}</span>
</div>
</div>
</div>
"""
    st.markdown(card_html, unsafe_allow_html=True)
    st.markdown("<br>", unsafe_allow_html=True)

    # --- 8.5 下載圖卡（完整 4 頁 PDF 與致富法則僅限開發者後台取得）---
    st.download_button(
        label="📸 下載天賦圖卡 (PNG)",
        data=img_bytes,
        file_name=f"天賦能量圖譜_{safe_file_name}.png",
        mime="image/png",
        type="primary",
        use_container_width=True
    )

    # --- 9. 社交分享功能 (Social Share) ---
    st.markdown("### 📤 分享你的天賦結果")
    st.write("點擊右上角複製按鈕，分享給朋友！")
    
    share_text = f"""
🎯 我的天賦能量圖譜測驗結果：
我是「{profile_short}」型！{icon}
⏱️ 決策風格：{speed_emoji} {speed_label}（{duration_text}）

🌟 我的天賦優勢：
{p_data['wealth_flow']}

🔥 我的黃金鐵三角：
{p_data['triangle']}

👉 快來測測看你的天賦屬性是什麼！
    """
    st.code(share_text.strip(), language=None)

    # --- 10. 詳細分析 (使用者角色排第一個) ---
    st.markdown("---")
    st.subheader("📖 深度角色解析")
    
    ordered_profiles = [final_profile] + [p for p in profile_details.keys() if p != final_profile]
    tab_titles = [
        f"★ {p.split(' ')[0]}（你的角色）" if p == final_profile else p.split(' ')[0]
        for p in ordered_profiles
    ]
    tabs = st.tabs(tab_titles)
    
    for p_name, p_tabs in zip(ordered_profiles, tabs):
        with p_tabs:
            detail_data = profile_details[p_name]
            st.markdown(f"### {p_name}")
            st.markdown(f"**核心頻率**：{detail_data['freq']}")
            st.markdown(f"**財富之流**：{detail_data['wealth_flow']}")
            
            c1, c2 = st.columns(2)
            with c1:
                st.success(f"**✅ 優勢**：\n{detail_data['strength']}")
                st.markdown(f"**🚀 成功方程式**：\n{detail_data['success']}")
            with c2:
                st.error(f"**⚠️ 盲點**：\n{detail_data['blindspot']}")
                st.markdown(f"**📉 失敗方程式**：\n{detail_data['failure']}")
                
            st.info(f"**💡 適合角色**：{detail_data['team_role']}")
            st.markdown(f"**👥 代表人物**：{detail_data['famous']}")
            st.caption(f"黃金鐵三角：{detail_data['triangle']} | 相反屬性：{detail_data['opposite']}")
    
    st.markdown("---")
    if st.button("重新測試 🔄"):
        st.session_state.responses = {}
        st.session_state.step = 0
        st.session_state.uname = ""
        st.session_state.uemail = ""
        st.session_state.start_time = None
        st.session_state.duration_sec = None
        st.session_state.pop("logged", None)
        st.session_state.pop("balloons_shown", None)
        st.query_params.clear()
        st.rerun()

    dot_color = {"高": "#22c55e", "中": "#eab308", "低": "#ef4444"}.get(c_level, "#64748b")
    st.markdown(
        f'<div style="text-align:right; margin-top:16px; font-size:12px; color:#475569;">'
        f'<span style="display:inline-block; width:7px; height:7px; border-radius:50%; '
        f'background-color:{dot_color}; margin-right:6px; vertical-align:middle; opacity:0.85;"></span>'
        f'v2.1</div>',
        unsafe_allow_html=True,
    )